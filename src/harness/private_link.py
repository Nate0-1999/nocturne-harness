"""Admission to the daemon's HTTP routes and live socket (SD-143)."""

import re

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

_LOCAL = frozenset({"127.0.0.1", "localhost", "rack.localhost", "[::1]"})
_AUTHORITY = re.compile(r"(?:[a-z0-9-]+(?:\.[a-z0-9-]+)*|\[::1\])(?::[0-9]+)?")


class PrivateEntry:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        origins = headers.getlist("origin")
        host = hosts[0].lower() if len(hosts) == 1 else ""
        local = host.rsplit(":", 1)[0] if re.search(r":\d+$", host) else host
        peer = scope.get("client")
        # WALL credentials / SD-143: a forwarding header cannot turn a browser into a local caller.
        direct = (
            peer
            and peer[0] in {"127.0.0.1", "::1"}
            and not any(name == "forwarded" or name.startswith("x-forwarded-") for name in headers)
        )
        page_navigation = (
            local != "rack.localhost"
            and scope.get("method") == "GET"
            and scope["path"] == "/"
            and not scope.get("query_string")
            and headers.get("sec-fetch-mode") == "navigate"
            and headers.get("sec-fetch-dest") == "document"
        )
        external = headers.get("sec-fetch-site") in {"cross-site", "same-site"}
        if direct and local in _LOCAL and _AUTHORITY.fullmatch(host):
            rack_navigation = (
                local == "rack.localhost"
                and scope["path"] == "/"
                and headers.get("sec-fetch-dest") == "iframe"
                and scope.get("method") == "GET"
            )
            if (not external or page_navigation or rack_navigation) and (
                not origins or origins == [f"http://{host}"]
            ):
                await self.app(scope, receive, send)
                return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            refusal = Response(status_code=403, headers={"Cache-Control": "no-store"})
            await refusal(scope, receive, send)


def protect_entry(app: FastAPI) -> FastAPI:
    app.add_middleware(PrivateEntry)
    return app
