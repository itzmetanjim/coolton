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


# uvicorn's default websockets backend warns about websockets' legacy API.
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_closed_websocket_on_an_idle_conversation_frees_its_handler(monkeypatch):
    """The page closes its socket on every tab hide. On a conversation with no new
    events the handler used to wait on its queue forever (uvicorn never cancels
    it), keeping a coroutine and a log subscriber per closed socket. Runs a real
    local uvicorn, since that's where a dropped connection goes unnoticed."""
    import asyncio
    import json
    import socket
    import threading
    import time

    import uvicorn
    import websockets
    from fastapi import FastAPI

    from web import conversation_log as log
    from web import conversations

    monkeypatch.setattr(conversations, "require_slack_id", lambda ws: "U1")
    monkeypatch.setattr(conversations, "_request_host", lambda ws: "127.0.0.1")
    monkeypatch.setattr(log, "is_owner", lambda cid, owner: True)
    monkeypatch.setattr(log, "read_events", lambda cid, after=0: [])
    ws_app = FastAPI()
    ws_app.include_router(conversations.router)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(ws_app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    cid = "idle-conversation"

    def subscribers():
        with log._subscribers_guard:
            return len(log._subscribers.get(cid, []))

    async def open_and_close(n):
        for _ in range(n):
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws/conversations/{cid}",
                                          origin=f"http://127.0.0.1:{port}"):
                await asyncio.sleep(0.05)

    async def live_event_arrives():
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/conversations/{cid}",
                                      origin=f"http://127.0.0.1:{port}") as ws:
            while not subscribers():
                await asyncio.sleep(0.01)
            log._notify_subscribers(cid, {"seq": 1, "type": "turn_status"})
            return json.loads(await asyncio.wait_for(ws.recv(), 5))

    try:
        assert (asyncio.run(live_event_arrives()))["type"] == "turn_status"
        asyncio.run(open_and_close(3))
        deadline = time.time() + 3
        while subscribers() and time.time() < deadline:
            time.sleep(0.05)
        assert subscribers() == 0
    finally:
        server.should_exit = True
        with log._subscribers_guard:
            parked = list(log._subscribers.get(cid, []))
        for callback in parked:  # unblock any parked handler so the server can stop
            callback({"seq": 10**9, "type": "x"})
        thread.join(timeout=10)
