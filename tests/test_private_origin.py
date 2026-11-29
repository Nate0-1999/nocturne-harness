"""The private phone entry is an owner capability at every transport (SD-133)."""

from hashlib import sha256

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from harness import packaged
from harness.daemon import create_app

ORIGIN = "https://phone.example.test:9443"
PROOF = "a" * 64


@pytest.fixture
def entry(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("stage")
    (web / "private-rack.html").write_text("module")
    monkeypatch.setenv("NOCTURNE_HOME", str(tmp_path))
    monkeypatch.setattr(packaged, "_runtime_web_assets", lambda: (web, None))
    monkeypatch.setattr(packaged, "create_dev_app", lambda path, **_: create_app(path))
    app = packaged.create_app()
    return tmp_path, TestClient(app, base_url="http://127.0.0.1:19123", client=("127.0.0.1", 51001))


def test_external_document_navigation_opens_only_the_local_page(entry):
    """A-118: a link can open the local Stage without granting its source site API access."""
    _, client = entry
    for site in ("cross-site", "same-site"):
        headers = {
            "sec-fetch-site": site,
            "sec-fetch-mode": "navigate",
            "sec-fetch-dest": "document",
        }
        page = client.get("/", headers=headers)
        assert page.status_code == 200 and page.text == "stage"
        assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert client.get("/v1/rack/query", headers=headers).status_code == 403
        assert client.post("/", headers=headers).status_code == 403
        assert client.get("/", headers={**headers, "sec-fetch-dest": "iframe"}).status_code == 403
        assert client.get("/", headers={**headers, "sec-fetch-mode": "no-cors"}).status_code == 403


def test_external_link_opens_only_the_proven_private_page(entry):
    """A-118: tapping a link on the phone grants only the top-level Stage navigation."""
    home, client = entry
    (home / "private-origin").write_text(ORIGIN)
    proof = home / "private-device-proof.sha256"
    proof.write_text(sha256(PROOF.encode()).hexdigest())
    headers = {
        "host": "phone.example.test:9443",
        "x-nocturne-device-proof": PROOF,
        "sec-fetch-mode": "navigate",
        "sec-fetch-dest": "document",
    }
    for site in ("cross-site", "same-site"):
        headers["sec-fetch-site"] = site
        page = client.get("/", headers=headers)
        assert (page.status_code, page.text) == (200, "stage")
        for path in ("/?thread=1", "/v1/rack/query"):
            assert client.get(path, headers=headers).status_code == 403
        assert client.post("/", headers=headers).status_code == 403
        for field, value in (
            ("sec-fetch-dest", "iframe"),
            ("sec-fetch-dest", "script"),
            ("sec-fetch-mode", "cors"),
            ("origin", "https://mail.example.test"),
            ("host", "other.example.test"),
        ):
            assert client.get("/", headers={**headers, field: value}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws", headers={**headers, "origin": ORIGIN}):
                pytest.fail("external socket opened")
    proof.unlink()
    assert client.get("/", headers=headers).status_code == 403


def test_packaged_lifespan_owns_phone_service(entry):
    """A-118: a daemon restart must clear stale proof and release the home on exit."""
    from harness.phone import _running

    home, client = entry
    verifier = home / "private-device-proof.sha256"
    verifier.touch()
    with client:
        assert _running(home) and not verifier.exists()
    assert not _running(home)


def test_admission_covers_html_api_and_socket_and_can_be_removed(entry):
    """A-118: the extra origin must never act as the owner without proof."""
    home, client = entry
    headers = {
        "host": "phone.example.test:9443",
        "origin": ORIGIN,
        "x-nocturne-device-proof": PROOF,
    }
    setting = home / "private-origin"
    for enabled, proven in ((False, False), (True, False), (True, True), (False, True)):
        if enabled:
            setting.write_text(ORIGIN)
        else:
            setting.unlink(missing_ok=True)
        if proven:
            (home / "private-device-proof.sha256").write_text(sha256(PROOF.encode()).hexdigest())
        allowed = enabled and proven
        for path in ("/", "/private-rack.html?rack_module=conversation", "/openapi.json"):
            assert client.get(path, headers=headers).status_code == (200 if allowed else 403)
        if allowed:
            with client.websocket_connect("/ws", headers=headers) as active:
                (home / "private-device-proof.sha256").unlink()
                while (message := active.receive())["type"] != "websocket.close":
                    pass
                assert message["code"] == 1008
        else:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/ws", headers=headers):
                    pytest.fail("private socket accepted")
        assert client.get("/").text == "stage"
    assert client.get("/", headers={"Origin": ORIGIN}).status_code == 403


def test_front_must_prove_the_exact_origin_on_each_request(entry):
    """A-118: a different site, missing assertion or duplicate cannot enter."""
    home, client = entry
    (home / "private-origin").write_text(ORIGIN)
    (home / "private-device-proof.sha256").write_text(sha256(PROOF.encode()).hexdigest())
    host = ("host", "phone.example.test:9443")
    proof = ("x-nocturne-device-proof", PROOF)
    for headers in (
        [host],
        [host, ("x-nocturne-device-proof", "other")],
        [host, proof, proof],
        [host, proof, ("origin", "https://second.example.test")],
        [("host", "second.example.test:9443"), proof],
        [("host", "phone.example.test"), proof],
        [("host", "127.0.0.1:19123"), proof],
    ):
        assert client.get("/", headers=headers).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws", headers=httpx.Headers(headers)):
                pytest.fail("unadmitted socket accepted")
    module = client.get("/private-rack.html?rack_module=conversation", headers=[host, proof])
    assert "frame-ancestors " + ORIGIN in module.headers["content-security-policy"]
    assert "sandbox allow-scripts;" in module.headers["content-security-policy"]
    assert "allow-same-origin" not in module.headers["content-security-policy"]
    with client.websocket_connect("/ws", headers=dict([host, proof, ("origin", ORIGIN)])) as active:
        (home / "private-origin").unlink()
        while (message := active.receive())["type"] != "websocket.close":
            pass
        assert message["code"] == 1008
