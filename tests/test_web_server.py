"""web/server.py's "/" route: its own auth gate, and the carve-out that lets
a sign-out or failed sign-in actually render instead of bouncing straight
back through /oauth/login (see web/auth.py's logout() for why that loop
happens — Hack Club Auth keeps its own SSO session coolton can't end)."""

import pytest
from fastapi.testclient import TestClient

from web import auth
from web.server import app, run


def test_run_defaults_to_localhost_not_all_interfaces(monkeypatch):
    """Caddy proxies to this port from the same host — 0.0.0.0 would needlessly
    expose the raw, cookie-authenticated app on every interface instead of
    just the one Caddy actually reaches it through."""
    captured = {}
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: captured.update(k))
    run()
    assert captured["host"] == "127.0.0.1"


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("COOLTON_WEB_SECRET", "test-secret")


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


def test_root_redirects_to_login_when_signed_out(client):
    resp = client.get("/")
    assert resp.status_code == 302
    assert resp.headers["location"] == "/oauth/login"


def test_root_serves_the_app_when_signed_in(client):
    token = auth.create_session_token("U1")
    client.cookies.set(auth.SESSION_COOKIE, token)
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"<html" in resp.content.lower()


def test_root_serves_the_app_for_signed_out_param_even_without_a_session(client):
    """The actual bug: without this carve-out, landing on /?signed_out=1 with
    no session cookie hits the same "not authed" branch as any other visit
    and redirects to /oauth/login before the frontend ever shows anything."""
    resp = client.get("/?signed_out=1")
    assert resp.status_code == 200
    assert b"<html" in resp.content.lower()


def test_root_serves_the_app_for_auth_error_param_even_without_a_session(client):
    resp = client.get("/?auth_error=exchange")
    assert resp.status_code == 200


def test_websocket_rejects_a_signed_out_viewer(client):
    with pytest.raises(Exception):
        with client.websocket_connect("/ws/conversations/missing?after=0"):
            pass


def test_websocket_accepts_a_signed_in_conversation(client, tmp_path, monkeypatch):
    monkeypatch.setenv("COOLTON_WEB_SECRET", "test-secret")
    monkeypatch.setenv("WEB_CONVERSATIONS_DIR", str(tmp_path))
    from web import conversation_log as log
    monkeypatch.setattr(log, "STORE_DIR", str(tmp_path))
    conversation_id = log.create_conversation("U1")
    log.append_event(conversation_id, {"type": "turn_status", "text": "Working"})

    token = auth.create_session_token("U1")
    client.cookies.set(auth.SESSION_COOKIE, token)
    url = f"/ws/conversations/{conversation_id}?after=0"
    with client.websocket_connect(url, headers={"origin": "http://testserver"}) as websocket:
        event = websocket.receive_json()
        assert event["type"] == "turn_status"
    # A page on another *.tanjim.org host gets the SameSite=Lax cookie too: its Origin gives it away.
    with pytest.raises(Exception):
        with client.websocket_connect(url, headers={"origin": "https://2390.proxy.tanjim.org"}) as websocket:
            websocket.receive_json()


def test_a_write_from_another_site_is_refused(monkeypatch):
    """A page on another *.tanjim.org host is the same site, so SameSite cookies would
    still ride along; its Origin gives it away."""
    from fastapi.testclient import TestClient

    from web import auth, server

    monkeypatch.setenv("COOLTON_WEB_SECRET", "test-secret")
    client = TestClient(server.app)
    client.cookies.set(auth.SESSION_COOKIE, auth.create_session_token("U1"))

    refused = client.post("/api/conversations", headers={"origin": "https://2390.proxy.tanjim.org"})
    assert refused.status_code == 403
    allowed = client.post("/api/conversations", headers={"origin": "http://testserver"})
    assert allowed.status_code != 403
