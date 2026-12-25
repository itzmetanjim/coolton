"""request_credentials_tool: the person gives credentials through a private form, they go
into the sandbox, and the model only learns which names were given."""

import contextlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import credentials_request as creds
from agent.turn_guard import TurnGuard
from listeners.actions import credentials_actions as actions

OWNER = "U0OWNER01"


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(creds, "_pending", {})
    monkeypatch.setattr(creds, "SECRETS_FILE", str(tmp_path / "credential_secrets.json"))
    monkeypatch.setattr(creds, "SECRETS_KEY_FILE", str(tmp_path / "credential_secrets.key"))
    monkeypatch.delenv(creds.SECRETS_ENV_KEY, raising=False)
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setenv("COOLTON_WEB_SECRET", "test-signing-secret")
    monkeypatch.setattr(creds, "WAIT_SECONDS", 5)


class FakeFiles:
    def __init__(self):
        self.data = {}

    def read(self, path, **kwargs):
        if path not in self.data:
            raise FileNotFoundError(path)
        return self.data[path].decode()

    def write(self, path, content):
        self.data[path] = content


@pytest.fixture
def sandbox(monkeypatch):
    box = SimpleNamespace(files=FakeFiles(), commands=[])
    monkeypatch.setattr("agent.sandbox_helpers.get_or_create_sandbox", lambda c, t, create=True: (box, {}))
    monkeypatch.setattr("agent.sandbox_helpers.run_command", lambda sb, cmd, **k: box.commands.append(cmd))
    monkeypatch.setattr("agent.sandbox_helpers.sandbox_use", lambda c, t: contextlib.nullcontext())
    return box


def _ctx(guard=None, user_id=OWNER):
    client = MagicMock()
    deps = SimpleNamespace(channel_id="C0CRED01", thread_ts="1.1", user_id=user_id, on_behalf_of="",
                           client=client, turn_guard=guard or TurnGuard(), run_started_at=time.time())
    return SimpleNamespace(deps=deps)


def _run_tool(ctx, credentials, answer):
    """Run the tool on a thread; `answer(request_id, blocks)` plays the person once the prompt is posted."""
    import importlib

    agent_mod = importlib.import_module("agent.agent")
    out = {}
    t = threading.Thread(target=lambda: out.update(result=agent_mod.request_credentials_tool(ctx, credentials)))
    t.start()
    for _ in range(200):
        if ctx.deps.client.chat_postEphemeral.called:
            break
        time.sleep(0.01)
    kwargs = ctx.deps.client.chat_postEphemeral.call_args.kwargs
    answer(kwargs)
    t.join(5)
    assert not t.is_alive()
    return out["result"], kwargs


def _button(kwargs, action_id):
    for block in kwargs["blocks"]:
        for el in block.get("elements") or []:
            if el.get("action_id") == action_id:
                return el
    raise AssertionError(action_id)


def _submit(kwargs, user, values):
    """Open the modal as `user` and submit it with `values`."""
    client, respond, ack = MagicMock(), MagicMock(), MagicMock()
    body = {"user": {"id": user}, "trigger_id": "trig", "response_url": "https://hooks.slack.test/r",
            "actions": [{"value": _button(kwargs, creds.OPEN_ACTION)["value"]}]}
    actions.handle_credentials_open(ack, body, client, respond)
    if not client.views_open.called:
        return None, respond
    view = client.views_open.call_args.kwargs["view"]
    state = {b["block_id"]: {"value": {"value": values.get(b["block_id"][5:], "")}}
             for b in view["blocks"] if b.get("block_id", "").startswith("cred_")}
    ack2 = MagicMock()
    actions.handle_credentials_submit(ack2, {"user": {"id": user}}, {**view, "state": {"values": state}})
    return view, respond


ASK = [{"name": "SLACK_BOT_TOKEN", "description": "Slack `xoxb-` bot token"},
       {"name": "SLACK_USER_TOKEN", "description": "Slack `xoxp-` user token"}]


def test_the_prompt_lists_what_is_asked_and_only_names_come_back(sandbox, monkeypatch):
    monkeypatch.setattr(creds, "update_prompt", lambda *a, **k: None)
    secret = "xoxb-1234567890-abcdefghijkl"

    def answer(kwargs):
        _submit(kwargs, OWNER, {"SLACK_BOT_TOKEN": secret})

    result, kwargs = _run_tool(_ctx(), ASK, answer)

    assert kwargs["user"] == OWNER
    assert kwargs["text"].startswith(f"<@{OWNER}> Coolton has requested the following credentials:\n")
    assert "`SLACK_BOT_TOKEN`: Slack `xoxb-` bot token" in kwargs["text"]
    assert _button(kwargs, creds.OPEN_ACTION)["style"] == "primary"
    assert secret not in result
    assert "provided SLACK_BOT_TOKEN" in result and "declined SLACK_USER_TOKEN" in result
    stored = sandbox.files.data[creds.CREDENTIALS_FILE].decode()
    assert stored == f"export SLACK_BOT_TOKEN={secret}\n"
    assert any("chmod 600" in c for c in sandbox.commands)
    from agent.redact import redact

    assert secret not in redact(f"token is {secret}", notify=False)


def test_given_credentials_stay_redacted_after_a_restart(sandbox, monkeypatch, tmp_path):
    """The live test echoed a key right after a deploy restarted coolton: redaction's list
    was in memory only."""
    import json

    from agent import redact

    monkeypatch.setattr(creds, "update_prompt", lambda *a, **k: None)
    secret = "test-key-1234-abcde"
    _run_tool(_ctx(), [{"name": "TEST_API_KEY", "description": ""}],
              lambda kw: _submit(kw, OWNER, {"TEST_API_KEY": secret}))
    assert secret not in open(creds.SECRETS_FILE).read()  # kept encrypted
    assert oct(__import__("os").stat(creds.SECRETS_FILE).st_mode & 0o777) == "0o600"

    monkeypatch.setattr(redact, "_runtime_secrets", {})  # a restart
    assert secret in redact.redact(f"value: {secret}", notify=False)
    assert creds.restore_redaction() == 1
    assert secret not in redact.redact(f"value: {secret}", notify=False)

    # Older than KEPT_DAYS: forgotten.
    kept = json.load(open(creds.SECRETS_FILE))
    kept[0]["at"] -= creds.KEPT_DAYS * 86400 + 1
    json.dump(kept, open(creds.SECRETS_FILE, "w"))
    monkeypatch.setattr(redact, "_runtime_secrets", {})
    assert creds.restore_redaction() == 0


def test_someone_else_cant_open_or_fill_the_form(sandbox, monkeypatch):
    monkeypatch.setattr(creds, "update_prompt", lambda *a, **k: None)
    seen = {}

    def answer(kwargs):
        view, respond = _submit(kwargs, "U0STRANGER", {"SLACK_BOT_TOKEN": "xoxb-stranger-token-000"})
        seen["view"] = view
        actions.handle_credentials_decline(MagicMock(), {"user": {"id": OWNER}, "response_url": "",
                                                         "actions": [{"value": _button(kwargs, creds.DECLINE_ACTION)["value"]}]},
                                           MagicMock())

    result, _ = _run_tool(_ctx(), ASK, answer)
    assert seen["view"] is None
    assert creds.CREDENTIALS_FILE not in sandbox.files.data
    assert "declined SLACK_BOT_TOKEN, SLACK_USER_TOKEN" in result


def test_values_with_quotes_are_shell_safe_and_merge_with_earlier_ones(sandbox, monkeypatch):
    monkeypatch.setattr(creds, "update_prompt", lambda *a, **k: None)
    sandbox.files.data[creds.CREDENTIALS_FILE] = b"export OLD_KEY=keep-me\n"
    _run_tool(_ctx(), [{"name": "API_KEY", "description": ""}],
              lambda kw: _submit(kw, OWNER, {"API_KEY": "a'b; rm -rf ~ $(x)"}))
    stored = sandbox.files.data[creds.CREDENTIALS_FILE].decode()
    assert stored.splitlines() == ["export OLD_KEY=keep-me", "export API_KEY='a'\"'\"'b; rm -rf ~ $(x)'"]


def test_a_steered_or_maintenance_turn_cant_ask(sandbox):
    import importlib

    agent_mod = importlib.import_module("agent.agent")
    for guard in (TurnGuard(steered_by_other="U0OTHER01"), TurnGuard(no_requester="the maintenance run")):
        ctx = _ctx(guard)
        assert agent_mod.request_credentials_tool(ctx, ASK).startswith("Error")
        ctx.deps.client.chat_postEphemeral.assert_not_called()


def test_bad_names_are_refused():
    assert creds.validate([{"name": "lowercase", "description": ""}])[1]
    assert creds.validate([{"name": "A", "description": ""}, {"name": "A", "description": ""}])[1]
    assert creds.validate([{"name": f"K{i}", "description": ""} for i in range(11)])[1]
    assert creds.validate([{"name": "GOOD_NAME", "description": "x"}]) == ([("GOOD_NAME", "x")], "")


def test_a_stopped_turn_withdraws_the_request(sandbox, monkeypatch):
    monkeypatch.setattr("agent.stop_store.stop_requested_for", lambda c, t, s: True)
    import importlib

    agent_mod = importlib.import_module("agent.agent")
    ctx = _ctx()
    result = agent_mod.request_credentials_tool(ctx, ASK)
    assert "withdrawn" in result and creds._pending == {}
    token = _button(ctx.deps.client.chat_postEphemeral.call_args.kwargs, creds.OPEN_ACTION)["value"]
    assert creds.check_token(token, OWNER) is None  # the button now says it has ended


# --- the web UI ------------------------------------------------------------------------------

@pytest.fixture
def web(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from web import conversation_log as log
    from web import conversations

    monkeypatch.setattr(log, "STORE_DIR", str(tmp_path / "web_conversations"))
    log._locks.clear()
    log._last_seq.clear()
    signed_in = {"id": OWNER}
    monkeypatch.setattr(conversations, "require_slack_id", lambda request: signed_in["id"])
    app = FastAPI()
    app.include_router(conversations.router)
    return SimpleNamespace(client=TestClient(app), log=log, signed_in=signed_in)


def _web_ctx(conversation_id):
    from agent.surfaces.web import WebSurface

    ctx = _ctx()
    ctx.deps.channel_id, ctx.deps.thread_ts = "web", conversation_id
    ctx.deps.surface = WebSurface(conversation_id, OWNER)
    return ctx


def _run_web_tool(ctx, web, answer):
    import importlib

    agent_mod = importlib.import_module("agent.agent")
    out = {}
    t = threading.Thread(target=lambda: out.update(result=agent_mod.request_credentials_tool(ctx, ASK)))
    t.start()
    cid = ctx.deps.thread_ts
    for _ in range(200):
        asked = [e for e in web.log.read_events(cid) if e["type"] == "credentials_request"]
        if asked:
            break
        time.sleep(0.01)
    answer(asked[0])
    t.join(5)
    assert not t.is_alive()
    return out["result"]


def test_the_web_form_saves_into_the_sandbox_and_never_logs_values(sandbox, web):
    cid = web.log.create_conversation(OWNER, "x")
    secret = "xoxb-web-0000000000-secret"
    replies = {}

    def answer(ev):
        assert [c["name"] for c in ev["credentials"]] == ["SLACK_BOT_TOKEN", "SLACK_USER_TOKEN"]
        url = f"/api/conversations/{cid}/credentials/{ev['request_id']}"
        web.signed_in["id"] = "U0STRANGER"  # not their conversation
        replies["stranger"] = web.client.post(url, json={"values": {"SLACK_BOT_TOKEN": "xoxb-not-theirs-0000"}})
        web.signed_in["id"] = OWNER
        replies["owner"] = web.client.post(url, json={"values": {"SLACK_BOT_TOKEN": secret, "NOT_ASKED": "zzzzzzzzzzzzzzz"}})
        replies["again"] = web.client.post(url, json={"decline": True})

    result = _run_web_tool(_web_ctx(cid), web, answer)

    assert replies["stranger"].status_code == 404
    assert replies["owner"].status_code == 200
    assert replies["again"].status_code == 409
    assert "provided SLACK_BOT_TOKEN" in result and secret not in result
    assert sandbox.files.data[creds.CREDENTIALS_FILE].decode() == f"export SLACK_BOT_TOKEN={secret}\n"
    events = web.log.read_events(cid)
    assert secret not in str(events)
    done = [e for e in events if e["type"] == "credentials_answered"]
    assert done and done[0]["provided"] == ["SLACK_BOT_TOKEN"] and not done[0]["withdrawn"]


def test_declining_on_the_web(sandbox, web):
    cid = web.log.create_conversation(OWNER, "x")
    result = _run_web_tool(_web_ctx(cid), web, lambda ev: web.client.post(
        f"/api/conversations/{cid}/credentials/{ev['request_id']}", json={"decline": True}))
    assert "declined SLACK_BOT_TOKEN, SLACK_USER_TOKEN" in result
    assert creds.CREDENTIALS_FILE not in sandbox.files.data
