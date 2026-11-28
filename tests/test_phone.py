"""SD-133: admitting a second device would give it the owner's build tools."""

import asyncio
import hashlib
import io
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from harness.phone import PhoneService, Tailnet, phone_nocturne
from harness.private_link import PrivateEntry

FIXTURE = Path(__file__).parent / "fixtures/phone"
AUTHORITY = "studio.tail-example.ts.net"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "signed out", "no HTTPS"])
async def test_unavailable_private_network_opens_nothing(tmp_path, monkeypatch, failure):
    """A-118: a setup error must not leave an old device credential active."""
    status = json.loads((FIXTURE / "status.json").read_text())
    monkeypatch.setenv("PHONE_FIXTURE", str(tmp_path))
    monkeypatch.setattr(
        shutil, "which", lambda _: None if failure == "missing" else str(FIXTURE / "tailscale")
    )
    monkeypatch.setattr(Path, "is_file", lambda _: False)
    if failure == "signed out":
        status["BackendState"] = "NeedsLogin"
    if failure == "no HTTPS":
        status["CertDomains"] = []
    (tmp_path / "status.json").write_text(json.dumps(status))
    for name in ("private-origin", "private-device-proof.sha256"):
        (tmp_path / name).touch()
    service = PhoneService(tmp_path, 1)
    service.choice.write_text(
        json.dumps({"revision": "saved", "id": "node-phone", "name": "phone"})
    )
    await service.start()
    try:
        async with asyncio.timeout(10):
            while not service.state.exists() or json.loads(service.state.read_text())[1] is None:
                await asyncio.sleep(0.025)
        state = io.StringIO()
        phone_nocturne(SimpleNamespace(home=tmp_path), state)
        assert {"missing": "Install", "signed out": "sign in", "no HTTPS": "HTTPS"}[
            failure
        ] in state.getvalue()
        assert not list(tmp_path.glob("private-*"))
        assert not (tmp_path / "mapping.json").exists()
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_one_phone_all_transports_revoke_and_off(tmp_path, monkeypatch, caplog):
    """A-118: only the approved device may use a browser route or hold its socket."""
    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    monkeypatch.chdir(project)
    shutil.copy(FIXTURE / "status.json", tmp_path)
    monkeypatch.setenv("PHONE_FIXTURE", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _: str(FIXTURE / "tailscale"))
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(tmp_path / "fixture.key"),
            "-out",
            str(tmp_path / "fixture.crt"),
            "-days",
            "1",
            "-subj",
            f"/CN={AUTHORITY}",
        ],
        check=True,
        capture_output=True,
    )
    outputs = io.StringIO()
    observed = []

    async def app(scope, receive, send):
        if scope["type"] == "websocket":
            ws = WebSocket(scope, receive, send)
            await ws.accept()
            await ws.receive()
        else:
            await PlainTextResponse("stage")(scope, receive, send)

    protected = PrivateEntry(app, tmp_path)

    async def daemon(scope, receive, send):
        headers = Headers(scope=scope)
        if headers.get("host") == AUTHORITY:
            proof = headers.getlist("x-nocturne-device-proof")
            assert len(proof) == 1
            assert not any(
                h.startswith(("x-forwarded-", "tailscale-")) or h == "forwarded" for h in headers
            )
            observed.append(proof[0])
        await protected(scope, receive, send)

    async def until(predicate):
        async with asyncio.timeout(10):
            while not predicate():
                await asyncio.sleep(0.025)

    async def fixture_tls(authority):
        port = json.loads((tmp_path / "fixture.json").read_text())["phone"]
        return await asyncio.open_connection(
            "127.0.0.1",
            port,
            ssl=ssl.create_default_context(cafile=tmp_path / "fixture.crt"),
            server_hostname=authority,
        )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(daemon, lifespan="off", proxy_headers=False, access_log=False)
        )
        runner = asyncio.create_task(server.serve(sockets=[listener]))
        service = PhoneService(tmp_path, port, fixture_tls)

        async def command(action):
            await asyncio.to_thread(
                phone_nocturne, SimpleNamespace(home=tmp_path), outputs, action, io.StringIO("1\n")
            )

        await service.start()
        try:
            await command("on")
            assert "Approved phone." in outputs.getvalue()
            first_digest = service.verifier.read_bytes()
            assert service.choice.stat().st_mode & 0o777 == 0o600
            await service.stop()
            assert not service.origin.exists() and not (tmp_path / "mapping.json").exists()
            await service.start()
            await until(service.verifier.exists)
            assert service.verifier.read_bytes() != first_digest
            info = json.loads((tmp_path / "fixture.json").read_text())
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            tls.check_hostname = False
            tls.verify_mode = ssl.CERT_NONE

            def ws(device):
                return connect(
                    "wss://" + AUTHORITY + "/ws",
                    host="127.0.0.1",
                    port=info[device],
                    ssl=tls,
                    proxy=None,
                    origin="https://" + AUTHORITY,
                )

            async with httpx.AsyncClient(verify=tls, trust_env=False) as client:

                async def visit(device, path):
                    return await client.get(
                        f"https://127.0.0.1:{info[device]}{path}",
                        headers={
                            "Host": AUTHORITY,
                            "X-Nocturne-Device-Proof": "untrusted",
                            "Forwarded": "untrusted",
                        },
                    )

                for path in ("/", "/private-rack.html", "/v1/threads", "/assets/index.js"):
                    allowed = await visit("phone", path)
                    assert (allowed.status_code, allowed.text) == (200, "stage")
                    assert (await visit("tablet", path)).status_code == 403
                with pytest.raises(InvalidStatus) as rejected:
                    async with ws("tablet"):
                        pytest.fail("second device upgraded")
                assert rejected.value.response.status_code == 403
                # A local browser may supply the identity fields, but its Host names loopback.
                local_page = await client.get(
                    f"http://127.0.0.1:{info['backend']}/",
                    headers={
                        "X-Forwarded-Host": AUTHORITY,
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-For": "100.64.0.1",
                        "Tailscale-User-Login": "owner@example.test",
                    },
                )
                assert local_page.status_code == 403
                token = observed[0]
                assert len(token) >= 43 and set(observed) == {token}
                assert token not in str(allowed.headers) + allowed.text + outputs.getvalue()
                digest = tmp_path / "private-device-proof.sha256"
                assert digest.read_text().strip() == hashlib.sha256(token.encode()).hexdigest()
                assert (tmp_path / "private-origin").read_text().strip() == "https://" + AUTHORITY
                assert set(project.iterdir()) == {project / ".git"}
                assert all(
                    (tmp_path / p).stat().st_mode & 0o777 == 0o600
                    for p in ("private-origin", digest.name)
                )
                get_addresses = Tailnet.addresses
                original_digest = digest.read_bytes()
                replies = 0

                def slow(network, device):
                    nonlocal replies
                    time.sleep(0.5)
                    addresses = get_addresses(network, device)
                    replies += 1
                    return addresses

                with monkeypatch.context() as patch:
                    patch.setattr(Tailnet, "addresses", slow)
                    async with ws("phone") as live:
                        await until(lambda: replies >= 4)
                        assert (await visit("phone", "/")).status_code == 200
                        assert digest.read_bytes() == original_digest
                        assert live.close_code is None
                        status_path = tmp_path / "status.json"
                        saved_status = status_path.read_text()
                        status_path.write_text(json.dumps({**json.loads(saved_status), "Peer": {}}))
                        async with asyncio.timeout(5):
                            await live.wait_closed()
                            assert live.close_code == 1008
                            assert not digest.exists()
                            assert (await visit("phone", "/")).status_code == 403
                        status_path.write_text(saved_status)
                await until(digest.exists)

                # A stopped reply must also close the existing socket without waiting
                # for the status process to finish.
                reading, release = threading.Event(), threading.Event()

                def stalled(network, device):
                    reading.set()
                    release.wait(10)
                    return get_addresses(network, device)

                async with ws("phone") as live:
                    with monkeypatch.context() as patch:
                        patch.setattr(Tailnet, "addresses", stalled)
                        assert await asyncio.to_thread(reading.wait, 2)
                        try:
                            async with asyncio.timeout(5):
                                await live.wait_closed()
                                assert live.close_code == 1008
                                assert not digest.exists()
                                assert (await visit("phone", "/")).status_code == 403
                        finally:
                            release.set()
                await until(digest.exists)
                async with ws("phone") as live:
                    await command("revoke")
                    with pytest.raises(ConnectionClosed):
                        await asyncio.wait_for(live.recv(), 5)
                await service.stop()
                await service.start()
                await until(
                    lambda: (
                        service.state.exists() and json.loads(service.state.read_text())[1] is True
                    )
                )
                info = json.loads((tmp_path / "fixture.json").read_text())
                assert (await visit("phone", "/")).status_code == 403
                assert not digest.exists()
                await command("on")
                info = json.loads((tmp_path / "fixture.json").read_text())
                async with ws("phone") as live:
                    await command("off")
                    with pytest.raises(ConnectionClosed):
                        await asyncio.wait_for(live.recv(), 5)
                assert not service.choice.exists() and not service.state.exists()
                assert (await client.get(f"http://127.0.0.1:{port}/")).status_code == 200
            assert not list(tmp_path.glob("private-*")) and not (tmp_path / "mapping.json").exists()
            assert token not in outputs.getvalue() + caplog.text
            assert set(project.iterdir()) == {project / ".git"}
        finally:
            await service.stop()
            server.should_exit = True
            await runner
