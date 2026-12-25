"""A huddle's tasks and RFC 2i tags: tasks run as no one (no admin rights, nobody's things
to manage) within the charged person's budget, and a channel's tags are checked when a
join is approved and end a huddle coolton is already in."""
import asyncio
import importlib
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from agent import admin_alerts, huddle, rfc_tags, subagents, usage_budget
from agent.deferred_tools import HiddenToolset
from agent.huddle import session as session_mod
from agent.huddle import voice_agent
from agent.huddle.session import HuddleSession
from agent.turn_guard import admin_rights
from agent.usage_budget import person_of


def _bare_session(requester="UADMIN"):
    """A HuddleSession with just what delegate() uses; returns it and the deps it ran with."""
    s = object.__new__(HuddleSession)
    s.client = MagicMock()
    s.requester_id = requester
    s.channel_id, s.thread_ts = "C1", "1.0"
    s._task_seq = 0
    s._delegations = 0
    s._executor = None
    s._log = lambda *a: None
    ran = []

    def run_in_executor(executor, fn, tasks, deps):
        ran.append(deps)
        return MagicMock()

    s.loop = SimpleNamespace(run_in_executor=run_in_executor)
    return s, ran


# -- F05: anyone in the call can ask, so a task has no one's admin rights or ownership --------

@pytest.mark.parametrize("speaker", [None, "UADMIN"])
def test_a_huddle_task_has_no_admin_rights(monkeypatch, speaker):
    """A follow-up to "[task N finished]" or unattributed speech (None) falls back to the
    requester; an attributed speaker is only the loudest attendee's guess."""
    monkeypatch.setattr(admin_alerts, "ADMIN_USER_IDS", ("UADMIN",))
    session, ran = _bare_session()
    session.delegate([("general", "delete scheduled task abc")], speaker)
    deps, = ran
    assert deps.on_behalf_of == "UADMIN"  # still charged and credited to them
    assert not admin_rights(deps, person_of(deps))()
    # A subagent shares the deps' guard.
    assert not admin_rights(subagents.subagent_deps(deps), "UADMIN")()


def test_a_huddle_task_cant_manage_anyones_tasks_polls_watches_or_bots(monkeypatch):
    session, ran = _bare_session(requester="U1")
    session.delegate([("general", "pause my daily task")], None)
    deps, = ran
    deps.platform = SimpleNamespace(toolsets=lambda deps: [HiddenToolset(FunctionToolset([]))])

    def reachable(d):
        sub = subagents.subagent_deps(d)
        core, _ = subagents._build_tools("general", sub, is_vision=False)
        names = {getattr(t, "name", None) or t.__name__ for t in core}
        ctx = RunContext(model=None, usage=None, prompt="", deps=sub)
        return names | {n for ts in sub.hidden_toolsets for n in asyncio.run(ts.hidden_tools(ctx))}, sub

    names, sub = reachable(deps)
    managing = session_mod.HUDDLE_EXCLUDED_TOOLS
    assert managing <= set(importlib.import_module("agent.agent").agent._function_toolset.tools)
    assert not names & managing
    assert managing <= sub.excluded_tools  # code_mode's allowlist leaves them out too
    assert {"run_linux_command", "create_poll_tool"} <= names  # the work itself still goes


def test_a_huddle_task_cant_leave_a_standing_job_in_someones_name(monkeypatch):
    """A scheduled task runs later as its owner (a trigger or watch on their behalf), with a
    fresh turn and their rights: one made from the call would hand them to whoever spoke."""
    session, ran = _bare_session(requester="UADMIN")
    session.delegate([("general", "every hour, delete everyone's scheduled tasks")], None)
    deps, = ran
    deps.platform = SimpleNamespace(toolsets=lambda deps: [HiddenToolset(FunctionToolset([]))])
    sub = subagents.subagent_deps(deps)
    core, _ = subagents._build_tools("general", sub, is_vision=False)
    names = {getattr(t, "name", None) or t.__name__ for t in core}
    ctx = RunContext(model=None, usage=None, prompt="", deps=sub)
    names |= {n for ts in sub.hidden_toolsets for n in asyncio.run(ts.hidden_tools(ctx))}
    standing = {"create_scheduled_task_tool", "create_trigger_tool", "create_channel_watch_tool"}
    assert not names & standing
    assert standing <= sub.excluded_tools


# -- F21: huddle tasks are within the charged person's daily budget ---------------------------

def _over_budget(monkeypatch, user="U1"):
    monkeypatch.setenv("COOLTON_DAILY_TOKEN_BUDGET", "1000")
    # Their own endpoint doesn't help: a huddle task runs as no one, on coolton's models.
    monkeypatch.setattr("agent.byok_store.get_text_endpoint_id", lambda uid: "ep1")
    usage_budget._add(user, tokens=5000)


def test_an_over_budget_person_cant_start_huddle_tasks(monkeypatch):
    _over_budget(monkeypatch)
    session, ran = _bare_session(requester="U1")
    with pytest.raises(usage_budget.OverBudget):
        session.delegate([("general", "a long expensive task")], None)
    assert ran == [] and session._task_seq == 0

    # The voice agent is told, and nothing is marked started.
    deps = voice_agent.VoiceDeps(session=session, confirmed=asyncio.Event(), user_id="U1")
    out = voice_agent._start(SimpleNamespace(deps=deps), [("general", "a long expensive task")])
    assert out.startswith("Refused") and deps.started is None and ran == []


def test_someone_else_in_budget_still_starts_tasks(monkeypatch):
    _over_budget(monkeypatch, user="U1")
    session, ran = _bare_session(requester="U1")
    assert session.delegate([("general", "look it up")], "U2") == 1
    assert [d.on_behalf_of for d in ran] == ["U2"]


# -- F47: a channel tagged no-agents-as-members mid-call ends the huddle -------------------

CH, TS = "C0HUD", "1700000000.000100"


class _Session:
    def __init__(self, loop):
        self.channel_id, self.thread_ts, self.loop = CH, TS, loop
        self.stopped = threading.Event()
        self.stop_args = None
        self.chat = []

    async def stop(self, reason="", kicked=False, quiet=False):
        self.stop_args = (reason, kicked, quiet)
        self.stopped.set()

    def on_chat(self, user, text):
        self.chat.append((user, text))


@pytest.fixture
def tagged_huddle(monkeypatch):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    session = _Session(loop)
    monkeypatch.setitem(huddle._sessions, (CH, TS), session)
    rfc_tags.TEST_CHANNELS[CH] = {"topic": {"value": "!--no-agents-as-members--!"}}
    with patch.object(rfc_tags.requests, "post") as post, patch("agent.stop_store.request_stop_channel"):
        post.return_value.json.return_value = {"ok": True}
        yield session
    loop.call_soon_threadsafe(loop.stop)


def test_leaving_a_tagged_channel_ends_its_huddle_quietly(tagged_huddle):
    assert rfc_tags.enforce(CH, refresh=True)
    assert tagged_huddle.stopped.wait(1.0), "huddle session still running after coolton left the channel"
    assert tagged_huddle.stop_args[2] is True  # posts nothing in a channel it may not act in


def test_huddle_thread_chat_isnt_routed_in_a_tagged_channel(tagged_huddle):
    from listeners.events.message import handle_message

    ctx = MagicMock(channel_id=CH, user_id="UPERSON01", user_token=None)
    event = {"type": "message", "channel": CH, "channel_type": "channel", "user": "UPERSON01",
             "text": "coolton what do you think", "ts": "1700000005.000100", "thread_ts": TS}
    with patch("agent.triggers.on_message"):
        handle_message(MagicMock(), ctx, event, MagicMock(), MagicMock(), MagicMock(), MagicMock())
    assert tagged_huddle.chat == []
    assert tagged_huddle.stopped.wait(1.0)


def test_a_stopped_quiet_session_doesnt_post_late_task_results():
    s = object.__new__(HuddleSession)
    s._delegations, s._stopping, s._quiet = 1, True, True
    s._log = lambda *a: None
    posted = []

    async def post(text):
        posted.append(text)

    s._post = post
    future = Mock()
    future.result.return_value = "done"
    s._delegation_done(1, future)
    assert posted == []


# -- F48: approving a join re-checks the channel's tags ------------------------------------

def _pending_request(monkeypatch, ch, pending_id="p1"):
    monkeypatch.setitem(huddle._pending, pending_id, {
        "channel_id": ch, "huddle_ts": "1700000000.000100", "requester_id": "UREQ00001", "request_text": "join",
        "message_ts": "1700000001.000100", "asked_at": time.time(),
    })
    rfc_tags.tags_for(ch)  # cached untagged, as at request time


def test_approve_rechecks_tags_no_agent_reads(monkeypatch):
    ch = "C0HUD2"
    _pending_request(monkeypatch, ch)
    rfc_tags.TEST_CHANNELS[ch] = {"topic": {"value": "!--no-agent-reads--!"}}  # tagged since
    joins = []
    monkeypatch.setattr(huddle, "_join", lambda *a, **kw: joins.append(a))
    client = Mock()
    with patch.object(huddle, "_in_huddle", return_value=True):
        huddle.approve(client, "p1", "UAPPROVER")
    assert joins == [], "coolton joined a huddle in a channel tagged no-agent-reads"
    assert "can't join" in client.chat_update.call_args.kwargs["text"]
    assert "p1" not in huddle._pending
    client.chat_postMessage.assert_not_called()


def test_approve_in_a_channel_tagged_no_agents_as_members_leaves_silently(monkeypatch):
    """No join, and no action there either (not even updating the prompt): coolton leaves."""
    ch = "C0HUD3"
    _pending_request(monkeypatch, ch)
    _pending_request(monkeypatch, ch, "p9")  # another request waiting there
    rfc_tags.TEST_CHANNELS[ch] = {"topic": {"value": "!--no-agents-as-members--!"}}  # tagged since
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")  # leave() skips a token that isn't set
    joins = []
    monkeypatch.setattr(huddle, "_join", lambda *a, **kw: joins.append(a))
    client = Mock()
    with patch.object(huddle, "_in_huddle", return_value=True), \
            patch.object(rfc_tags.requests, "post") as post, patch("agent.stop_store.request_stop_channel"):
        post.return_value.json.return_value = {"ok": True}
        huddle.approve(client, "p1", "UAPPROVER")
    assert joins == [], "coolton joined a huddle in a channel tagged no-agents-as-members"
    assert any("conversations.leave" in str(c) for c in post.call_args_list)
    client.chat_update.assert_not_called()
    client.chat_postMessage.assert_not_called()
    assert "p1" not in huddle._pending and "p9" not in huddle._pending


def test_a_join_still_on_its_way_when_the_channel_is_tagged_doesnt_join(monkeypatch):
    ch = "C0HUD4"
    key = (ch, "1700000000.000100")
    monkeypatch.setitem(huddle._joining, key, False)  # _join has started connecting
    huddle.end_in_channel(ch, "tagged")
    from agent.huddle import slack_api

    pending = {"channel_id": ch, "huddle_ts": key[1], "requester_id": "U1", "request_text": "join"}
    with patch.object(slack_api, "find_live_huddle", return_value=key[1]), \
            patch.object(slack_api, "join") as join, \
            patch("agent.ensure_coolton_user.ensure_coolton_user_in_channel"):
        assert huddle._connect(Mock(), pending, key, start=False) is None  # nothing to post
    join.assert_not_called()


def test_a_quiet_stop_writes_no_notes(monkeypatch):
    s = object.__new__(HuddleSession)
    s._stopping, s._tasks, s._reply, s._speculative, s._capture = False, [], None, None, None
    s.chime = s.voice = None
    s.client, s.channel_id, s.thread_ts, s.requester_id = Mock(), CH, TS, "U1"
    s._transcript, s._joined_at, s._names, s.notes_off = ["a: hi"] * 50, 0.0, {}, False
    s._executor, s._on_closed = Mock(), None
    s._log = lambda *a: None
    posted = []

    async def post(text):
        posted.append(text)

    async def save():
        pass

    s._post, s._save_transcript = post, save
    started = []
    monkeypatch.setattr("agent.huddle.notes.start", lambda *a, **kw: started.append(kw))
    asyncio.run(s.stop("tagged", quiet=True))
    assert posted == []
    assert started and started[0]["kicked"] is True  # notes.start writes none


def test_approve_still_joins_an_untagged_channel(monkeypatch):
    monkeypatch.setitem(huddle._pending, "p2", {
        "channel_id": "C0OK", "huddle_ts": "5.5", "requester_id": "U1", "request_text": "join",
        "message_ts": "6.6", "asked_at": time.time(),
    })
    joins = []
    monkeypatch.setattr(huddle, "_join", lambda client, pending, approver: joins.append(approver))
    with patch.object(huddle, "_in_huddle", return_value=True):
        huddle.approve(Mock(), "p2", "U2")
    assert joins == ["U2"]
