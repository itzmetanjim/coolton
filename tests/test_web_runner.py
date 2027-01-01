"""web.runner.submit_message — the same active-run/steering rule Slack follows
(listeners/events/message.py): don't race a second turn alongside one already
in flight, fold the message into it instead."""

import time
from unittest.mock import Mock

import pytest

from web import conversation_log as log


@pytest.fixture(autouse=True)
def tmp_store(monkeypatch, tmp_path):
    # Every test in this file exercises steering/ban/turn-start behavior, not
    # the policy opt-in gate itself (see the two tests that override this
    # below) — default to "already consented" so they aren't all incidentally
    # coupled to it.
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda uid: True)
    monkeypatch.setattr("agent.active_runs._active_since", {})


@pytest.fixture
def conversation_id():
    return log.create_conversation("U1")


def test_resume_turn_submits_run_turn_without_a_new_user_message_event(conversation_id, monkeypatch):
    """Unlike submit_message, resume_turn must NOT append a new user_message
    event — the original message (at message_seq) is already in the log from
    before the crash; re-appending it would duplicate it."""
    from web import runner

    submitted = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a, **k: submitted.append((fn, a)))
    runner.resume_turn(conversation_id, "U1", "hello", 3)

    assert log.read_events(conversation_id) == []
    assert len(submitted) == 1
    fn, args = submitted[0]
    assert fn is runner._run_turn
    assert args == (conversation_id, "U1", "hello", 3, [])


def test_submit_message_records_a_user_message_event(conversation_id, monkeypatch):
    from web import runner

    submitted = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: submitted.append((fn, a)))
    runner.submit_message(conversation_id, "U1", "hello")

    events = log.read_events(conversation_id)
    assert events[0]["type"] == "user_message"
    assert events[0]["text"] == "hello"
    assert events[0]["user_id"] == "U1"
    assert len(submitted) == 1


def test_submit_message_starts_a_fresh_turn_when_nothing_is_active(conversation_id, monkeypatch):
    from web import runner

    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append((fn, a)))
    runner.submit_message(conversation_id, "U1", "hello")

    assert len(calls) == 1
    fn, args = calls[0]
    assert fn is runner._run_turn
    assert args[0] == conversation_id
    assert args[1] == "U1"
    assert args[2] == "hello"


def test_submit_message_steers_into_an_active_run_instead_of_starting_a_new_one(conversation_id, monkeypatch):
    from agent.active_runs import mark_run_started
    from web import runner

    mark_run_started("web", conversation_id, time.time())
    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append((fn, a)))

    runner.submit_message(conversation_id, "U1", "keep going")

    assert calls == []  # no new turn started
    from agent.steering_store import peek_steering_messages
    queued = peek_steering_messages("web", conversation_id)
    assert len(queued) == 1
    assert queued[0]["text"] == "keep going"

    from agent.steering_store import clear_steering_messages
    clear_steering_messages("web", conversation_id)


def test_submit_message_reacts_to_the_steered_message_with_a_checkmark(conversation_id, monkeypatch):
    from agent.active_runs import mark_run_started
    from web import runner

    mark_run_started("web", conversation_id, time.time())
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: None)

    runner.submit_message(conversation_id, "U1", "keep going")

    events = log.read_events(conversation_id)
    reaction_events = [e for e in events if e["type"] == "reaction"]
    assert len(reaction_events) == 1
    assert reaction_events[0]["emoji"] == "white_check_mark"

    from agent.steering_store import clear_steering_messages
    clear_steering_messages("web", conversation_id)


def test_run_turn_calls_run_agent_turn_with_the_web_channel_and_surface(conversation_id, monkeypatch):
    from web import runner

    captured = {}

    def fake_run_agent_turn(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("listeners.events.turn.run_agent_turn", fake_run_agent_turn)
    monkeypatch.setattr(runner, "_client", lambda: Mock())

    runner._run_turn(conversation_id, "U1", "hi", message_seq=1, attachments=[])

    assert captured["channel_id"] == "web"
    assert captured["thread_ts"] == conversation_id
    assert captured["user_id"] == "U1"
    assert captured["text"] == "hi"
    assert captured["surface"].name == "web"
    assert captured["surface"].target_seq == 1

    events = log.read_events(conversation_id)
    assert events[0]["type"] == "turn_start"


def test_run_turn_reports_an_error_if_run_agent_turn_itself_raises(conversation_id, monkeypatch):
    from web import runner

    def boom(**kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("listeners.events.turn.run_agent_turn", boom)
    monkeypatch.setattr(runner, "_client", lambda: Mock())

    runner._run_turn(conversation_id, "U1", "hi", message_seq=1, attachments=[])

    events = log.read_events(conversation_id)
    assert events[-1]["type"] == "turn_end"
    assert events[-1]["state"] == "error"


def test_submit_message_banned_user_never_starts_or_steers_a_turn(conversation_id, monkeypatch):
    """listeners.events.turn.run_agent_turn checks is_banned() too, but that
    guard only fires for a fresh turn — a message folded into a run already in
    flight via queue_steering_message never reaches it. submit_message must
    check first, before either the fresh-turn or steering branch."""
    from web import runner

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append((fn, a)))

    runner.submit_message(conversation_id, "U1", "hello")

    assert calls == []
    events = log.read_events(conversation_id)
    assert events[0]["type"] == "user_message"  # still recorded, not swallowed
    assert events[-1]["type"] == "turn_end"
    assert events[-1]["state"] == "error"


def test_submit_message_banned_user_cannot_steer_an_active_run(conversation_id, monkeypatch):
    from agent.active_runs import mark_run_started
    from web import runner

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    mark_run_started("web", conversation_id, time.time())
    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append((fn, a)))

    runner.submit_message(conversation_id, "U1", "keep going")

    assert calls == []
    from agent.steering_store import peek_steering_messages
    assert peek_steering_messages("web", conversation_id) == []


def test_submit_message_without_policy_consent_never_starts_a_turn(conversation_id, monkeypatch):
    """Slack gates every turn on agent.policy_consent.ensure_consent before it
    ever reaches run_agent_turn; nothing on the web path called it. A Hack
    Club Auth account with no recorded consent must not be able to drive the
    full toolset just by never having DMed coolton on Slack."""
    from web import runner

    monkeypatch.setattr("agent.policy_consent.has_consent", lambda uid: False)
    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append((fn, a)))

    runner.submit_message(conversation_id, "U1", "hello")

    assert calls == []
    events = log.read_events(conversation_id)
    assert events[0]["type"] == "user_message"
    assert any("opt in" in e.get("text", "") for e in events if e["type"] == "policy_prompt")
    assert events[-1]["type"] == "turn_end"
    assert events[-1]["state"] == "error"


def test_submit_message_names_an_unnamed_conversation_after_the_first_message(monkeypatch):
    from web import runner

    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: None)
    cid = log.create_conversation("U1")
    assert log.get_conversation_meta(cid)["title"] == ""

    runner.submit_message(cid, "U1", "fix the caddy config on the box")
    assert log.get_conversation_meta(cid)["title"] == "fix the caddy config on the box"


def test_submit_message_never_renames_a_conversation_that_already_has_a_title(monkeypatch):
    from web import runner

    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: None)
    cid = log.create_conversation("U1", title="Named by hand")

    runner.submit_message(cid, "U1", "something else entirely")
    assert log.get_conversation_meta(cid)["title"] == "Named by hand"


# wake_conversation — a background job finishing with no active run starts a
# fresh turn the same way a real user message would, minus the HTTP POST
# (see agent.background_jobs_poller).


def test_wake_conversation_posts_a_banner_and_starts_a_turn(conversation_id, monkeypatch):
    from web import runner

    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a, **k: calls.append((fn, a)))
    runner.wake_conversation(conversation_id, "U1", "background job finished", "here's what happened", "U0OWNER")

    events = log.read_events(conversation_id)
    assert events[0]["type"] == "agent_message"
    assert events[0]["variant"] == "final"
    assert events[0]["text"] == "background job finished"

    assert len(calls) == 1
    fn, args = calls[0]
    assert fn is runner._run_turn
    assert args == (conversation_id, "U1", "here's what happened", events[0]["seq"], [], "U0OWNER")


class _BusyExecutor:
    """Every worker busy: submitted turns wait in the queue until run_next()."""

    def __init__(self):
        self.queue = []

    def submit(self, fn, *args, **kwargs):
        self.queue.append((fn, args, kwargs))

    def run_next(self):
        fn, args, kwargs = self.queue.pop(0)
        fn(*args, **kwargs)


def test_a_message_sent_while_the_first_turn_is_still_queued_steers_into_it(conversation_id, monkeypatch):
    """The first turn hasn't reached a worker yet (so run_agent_turn hasn't marked
    it started); the second message must still fold into it, not queue a second
    turn that later runs alongside it on the same history."""
    from agent.steering_store import peek_steering_messages
    from web import runner

    busy = _BusyExecutor()
    monkeypatch.setattr(runner, "_executor", busy)
    runner.submit_message(conversation_id, "U1", "first")
    runner.submit_message(conversation_id, "U1", "second")

    assert len(busy.queue) == 1
    assert [m["text"] for m in peek_steering_messages("web", conversation_id)] == ["second"]


def test_a_queued_turn_that_never_starts_leaves_the_conversation_idle(conversation_id, monkeypatch):
    """run_agent_turn refuses some turns before marking them started (a banned
    owner): the queued mark must not keep steering later messages for hours."""
    from agent.active_runs import is_run_active
    from web import runner

    busy = _BusyExecutor()
    monkeypatch.setattr(runner, "_executor", busy)
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **kw: "refused")
    monkeypatch.setattr(runner, "_client", lambda: Mock())
    runner.submit_message(conversation_id, "U1", "first")
    assert is_run_active("web", conversation_id)

    busy.run_next()

    assert not is_run_active("web", conversation_id)


def test_a_turn_ending_keeps_the_mark_of_the_turn_queued_after_it(conversation_id, monkeypatch):
    from agent.active_runs import is_run_active, mark_run_finished, mark_run_started
    from web import runner

    busy = _BusyExecutor()
    monkeypatch.setattr(runner, "_executor", busy)
    monkeypatch.setattr(runner, "_client", lambda: Mock())

    def fake_run_agent_turn(**kw):
        started = time.time() + 1
        mark_run_started("web", conversation_id, started)
        mark_run_finished("web", conversation_id, started)
        # The conversation is idle again: the next message queues its own turn.
        runner.submit_message(conversation_id, "U1", "next")

    monkeypatch.setattr("listeners.events.turn.run_agent_turn", fake_run_agent_turn)
    runner.submit_message(conversation_id, "U1", "first")
    busy.run_next()

    assert len(busy.queue) == 1
    assert is_run_active("web", conversation_id)


def test_a_wake_landing_while_a_message_turn_is_queued_folds_into_it(conversation_id, monkeypatch):
    """A background job / wait / watch decided to wake the conversation, and the
    owner's message queued a turn before the wake ran: the wake must steer into
    that turn, not queue a second one beside it."""
    from agent.steering_store import peek_steering_messages
    from web import runner

    busy = _BusyExecutor()
    monkeypatch.setattr(runner, "_executor", busy)
    runner.submit_message(conversation_id, "U1", "hi")
    runner.wake_conversation(conversation_id, "AUTOMATED", "job finished", "[SYSTEM: job done]", "U1")

    assert len(busy.queue) == 1
    assert [m["text"] for m in peek_steering_messages("web", conversation_id)] == ["[SYSTEM: job done]"]
    assert [e["type"] for e in log.read_events(conversation_id)] == ["user_message"]


def test_a_turn_queued_for_a_conversation_deleted_meanwhile_never_runs(conversation_id, monkeypatch):
    import os
    from unittest.mock import patch

    from agent.active_runs import is_run_active
    from web import runner

    busy = _BusyExecutor()
    monkeypatch.setattr(runner, "_executor", busy)
    ran = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **kw: ran.append(kw))
    monkeypatch.setattr(runner, "_client", lambda: Mock())
    runner.submit_message(conversation_id, "U1", "hi")
    with patch("agent.sandbox_helpers.kill_thread_sandbox"):
        log.delete_conversation(conversation_id)

    busy.run_next()

    assert ran == []
    assert not os.path.exists(log._path(conversation_id))
    assert not is_run_active("web", conversation_id)


def test_the_model_is_told_the_names_of_a_messages_attachments(conversation_id, monkeypatch):
    """Turn and steering text both name every attachment (not just the images the model
    sees), so it knows to download the rest; the recorded message stays as typed."""
    from agent.active_runs import mark_run_started
    from agent.steering_store import clear_steering_messages, peek_steering_messages
    from web import runner

    files = [{"id": "a1", "name": "report.pdf", "media_type": "application/pdf"},
             {"id": "a2", "name": "shot.png", "media_type": "image/png"}]
    note = " [attachments: report.pdf, shot.png; not opened: download_attachments_to_sandbox]"
    calls = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a: calls.append(a))
    runner.submit_message(conversation_id, "U1", "summarize this", files)
    assert calls[0][2] == "summarize this" + note
    assert log.read_events(conversation_id)[0]["text"] == "summarize this"

    mark_run_started("web", conversation_id, time.time())
    runner.submit_message(conversation_id, "U1", "and this", files[:1])
    assert peek_steering_messages("web", conversation_id)[0]["text"] == (
        "and this [attachments: report.pdf; not opened: download_attachments_to_sandbox]")
    clear_steering_messages("web", conversation_id)
