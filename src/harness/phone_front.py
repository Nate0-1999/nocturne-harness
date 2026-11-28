"""Forward admitted Serve requests to the existing loopback daemon (SD-133)."""

import asyncio
import contextlib
import subprocess
import sys

import httpx
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

_PROOF = b"x-nocturne-device-proof"
_HOP = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"proxy-connection",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}
_SIGNER = (
    '=anchor apple generic and certificate leaf[subject.OU] = "W5364U7YZB" and '
    '(identifier "io.tailscale.ipn.macsys.network-extension" or '
    'identifier "io.tailscale.ipn.macos.network-extension")'
)


def peer_pid(peer, local):
    """Find the client half of this exact established IPv4 loopback connection."""
    if not peer or not local or peer[0] != "127.0.0.1" or local[0] != "127.0.0.1":
        return None
    if sys.platform != "darwin":
        return None
    result = subprocess.run(
        [
            "/usr/sbin/lsof",
            "-nP",
            "-a",
            f"-i4TCP@127.0.0.1:{local[1]}",
            "-sTCP:ESTABLISHED",
            "-Fpn",
        ],
        capture_output=True,
        timeout=3,
    )
    if result.returncode:
        return None
    endpoint = f"n127.0.0.1:{peer[1]}->127.0.0.1:{local[1]}".encode()
    owners = []
    pid = None
    for field in result.stdout.splitlines():
        if field.startswith(b"p"):
            pid = int(field[1:]) if field[1:].isdigit() else None
        elif field == endpoint:
            owners.append(pid)
    return owners[0] if len(owners) == 1 else None


def signed_serve(peer, local):
    pid = peer_pid(peer, local)
    return (
        pid
        and subprocess.run(
            ["/usr/bin/codesign", "--verify", "-R", _SIGNER, str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).returncode
        == 0
    )


def _headers(raw, upgrade=False):
    nominated = {
        v.strip().lower()
        for k, value in raw
        if k.lower() == b"connection"
        for v in value.split(b",")
    }
    return [
        (k, v)
        for k, v in raw
        if k.lower() not in (_HOP | nominated | {_PROOF})
        and not k.lower().startswith((b"x-forwarded-", b"tailscale-"))
        and k.lower() != b"forwarded"
        and not (upgrade and k.lower().startswith(b"sec-websocket-"))
    ]


class PhoneFront:
    def __init__(self, authority, daemon_port, device_addresses, trusted_peer=signed_serve):
        self.authority = authority
        self.port = daemon_port
        self.device_addresses = device_addresses
        self.trusted_peer = trusted_peer
        self.device = None
        self.proof = ""
        self.active = set()
        self.startup_check = None

    def revoke(self):
        self.device = None
        self.proof = ""
        for task in tuple(self.active):
            task.cancel()

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        proof, device = self.proof, self.device
        websocket = scope["type"] == "websocket"
        if self.startup_check and headers.get("x-nocturne-phone-check") == self.startup_check:
            if await asyncio.to_thread(self.trusted_peer, scope["client"], scope["server"]):
                self.startup_check = None
        # WALL credentials / SD-133: headers describe a phone only after the OS
        # identifies the process that wrote them. Never trust a forwarded ASGI peer.
        permitted = (
            device
            and headers.getlist("host") == [self.authority]
            and headers.getlist("x-forwarded-host") == [self.authority]
            and headers.getlist("x-forwarded-proto") == ["https"]
            and len(headers.getlist("x-forwarded-for")) == 1
            and bool(headers.get("tailscale-user-login"))
            and "tailscale-funnel-request" not in headers
            and (not websocket or headers.getlist("origin") == ["https://" + self.authority])
        )
        if permitted:
            try:
                permitted = await asyncio.to_thread(
                    self.trusted_peer, scope["client"], scope["server"]
                )
                if permitted:
                    addresses = await asyncio.to_thread(self.device_addresses, device)
                    permitted = headers["x-forwarded-for"] in addresses and self.proof == proof
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                permitted = False
        if not permitted:
            if websocket:
                await send({"type": "websocket.close", "code": 1008})
            else:
                await Response(status_code=403, headers={"Cache-Control": "no-store"})(
                    scope, receive, send
                )
            return
        task = asyncio.current_task()
        self.active.add(task)
        try:
            # Host, browser Origin and Fetch Metadata must survive unchanged.
            # Reject attempts to nominate them as hop-by-hop headers.
            fields = _headers(scope["headers"], websocket)
            for name in (
                "host",
                "origin",
                "sec-fetch-site",
                "sec-fetch-mode",
                "sec-fetch-dest",
                "sec-fetch-user",
            ):
                if Headers(raw=fields).getlist(name) != headers.getlist(name):
                    if websocket:
                        await send({"type": "websocket.close", "code": 1008})
                    else:
                        await Response(status_code=403)(scope, receive, send)
                    return
            fields.append((_PROOF, proof.encode("ascii")))
            path = scope["raw_path"] + (
                b"?" + scope["query_string"] if scope["query_string"] else b""
            )
            if websocket:
                await self.socket(WebSocket(scope, receive, send), path, fields)
            else:
                request = Request(scope, receive)
                url = httpx.URL(f"http://127.0.0.1:{self.port}").copy_with(raw_path=path)
                async with httpx.AsyncClient(trust_env=False, timeout=None) as client:
                    async with client.stream(
                        request.method, url, headers=fields, content=request.stream()
                    ) as upstream:
                        response = StreamingResponse(
                            upstream.aiter_raw(), status_code=upstream.status_code
                        )
                        response.raw_headers = _headers(upstream.headers.raw)
                        await response(scope, receive, send)
        except (OSError, httpx.HTTPError, WebSocketException):
            if websocket:
                with contextlib.suppress(RuntimeError, OSError):
                    await send({"type": "websocket.close", "code": 1011})
            else:
                with contextlib.suppress(RuntimeError, OSError):
                    await Response(status_code=502)(scope, receive, send)
        except asyncio.CancelledError:
            if websocket:
                with contextlib.suppress(RuntimeError, OSError):
                    await send({"type": "websocket.close", "code": 1008})
            else:
                with contextlib.suppress(RuntimeError, OSError):
                    await Response(status_code=403)(scope, receive, send)
        finally:
            self.active.discard(task)

    async def socket(self, socket, path, fields):
        # The URI supplies Host. The explicit host and port pin the TCP dial to the daemon.
        extra = [(k.decode("ascii"), v.decode("latin1")) for k, v in fields if k.lower() != b"host"]
        async with connect(
            "ws://" + self.authority + path.decode("ascii"),
            host="127.0.0.1",
            port=self.port,
            proxy=None,
            additional_headers=extra,
            subprotocols=socket.scope["subprotocols"] or None,
            max_size=None,
            close_timeout=1,
        ) as upstream:
            await socket.accept(subprotocol=upstream.subprotocol)

            async def to_daemon():
                while True:
                    event = await socket.receive()
                    if event["type"] == "websocket.disconnect":
                        return
                    await upstream.send(
                        event["bytes"] if event.get("bytes") is not None else event["text"]
                    )

            async def to_phone():
                async for data in upstream:
                    if isinstance(data, bytes):
                        await socket.send_bytes(data)
                    else:
                        await socket.send_text(data)

            tasks = [asyncio.create_task(f()) for f in (to_daemon, to_phone)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(WebSocketDisconnect, RuntimeError):
                await socket.close(
                    upstream.close_code if upstream.close_code in (1000, 1008) else 1001
                )
