"""Scheduled tasks made in the web UI (channel_id "web", thread_ts = the web
conversation) run as turns in that conversation, never through Slack."""

import os

import pytest

from agent import scheduler
from web import conversation_log as log

OWNER = "UWEBOWNER"


@pytest.fixture(autouse=True)
def stores(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "SCHEDULED_TASKS_FILE", str(tmp_path / "scheduled_tasks.json"))
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(log, "STORE_DIR", str(tmp_path / "web_conversations"))
    log._locks.clear()
    log._last_seq.clear()
    monkeypatch.setattr("agent.active_runs._active_since", {})
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")


@pytest.fixture
def slack_posts(monkeypatch):
    """Every Slack post the scheduler makes (a web task's run should make none)."""
    calls = []

    class FakeClient:
        def __init__(self, token=None):
            pass

        def chat_postMessage(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "ts": "1.1"}

    monkeypatch.setattr(scheduler, "WebClient", FakeClient)
    return calls


def _web_task(conversation_id: str, prompt: str = "daily digest", **kwargs) -> str:
    result = scheduler.create_scheduled_task(OWNER, "web", conversation_id, prompt, "0 9 * * *", **kwargs)
    assert result.startswith("Created"), result
    return scheduler._load_tasks()["tasks"][0]["id"]


def _task() -> dict:
    return scheduler._load_tasks()["tasks"][0]


def test_a_web_task_runs_a_turn_in_its_conversation_not_in_slack(slack_posts, monkeypatch):
    calls = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **k: calls.append(k) or "ok")
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: fn(*a, **k))
    conversation_id = log.create_conversation(OWNER)
    task_id = _web_task(conversation_id)

    scheduler._fire_task(task_id)

    assert slack_posts == []
    [turn] = calls
    assert (turn["channel_id"], turn["thread_ts"], turn["user_id"]) == ("web", conversation_id, OWNER)
    assert turn["surface"].name == "web" and turn["scheduled_task_id"] == task_id and turn["quiet"] is False
    banners = [e for e in log.read_events(conversation_id) if e["type"] == "agent_message"]
    assert len(banners) == 1 and "daily digest" in banners[0]["text"]
    assert turn["message_ts"] == str(banners[0]["seq"])
    task = _task()
    assert task["last_outcome"] == "ok" and task["last_thread_ts"] == conversation_id
    assert task["next_run_at"] is not None


def test_a_quiet_web_task_shows_no_banner(slack_posts, monkeypatch):
    calls = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **k: calls.append(k) or "skipped")
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: fn(*a, **k))
    conversation_id = log.create_conversation(OWNER)
    task_id = _web_task(conversation_id, quiet=True)

    scheduler._fire_task(task_id)

    assert slack_posts == []
    [turn] = calls
    assert turn["surface"].name == "web" and turn["thread_ts"] == conversation_id
    assert turn["quiet"] is True and turn["scheduled_task_id"] == task_id
    assert not [e for e in log.read_events(conversation_id) if e["type"] == "agent_message"]
    assert _task()["last_outcome"] == "skipped"


def test_a_deleted_web_conversation_is_not_recreated_and_the_task_pauses(slack_posts, monkeypatch):
    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: submitted.append(fn))
    conversation_id = log.create_conversation(OWNER)
    task_id = _web_task(conversation_id)
    log.delete_conversation(conversation_id)

    scheduler._fire_task(task_id)

    assert submitted == [] and slack_posts == []
    assert not os.path.exists(log._path(conversation_id))
    assert log.get_conversation_meta(conversation_id) is None
    task = _task()
    assert task["paused"] is True and "deleted" in task["last_error"]


def test_three_failed_web_runs_pause_the_task_and_dm_the_owner(slack_posts, monkeypatch):
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **k: "error:boom")
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: fn(*a, **k))
    conversation_id = log.create_conversation(OWNER)
    task_id = _web_task(conversation_id)

    for _ in range(scheduler.MAX_CONSECUTIVE_FAILURES):
        scheduler._fire_task(task_id)

    assert _task()["paused"] is True
    [dm] = slack_posts
    assert dm["channel"] == OWNER and "the web UI" in dm["text"] and "<#web>" not in dm["text"]


def test_a_web_task_skips_a_run_while_its_conversation_is_busy(slack_posts, monkeypatch):
    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: submitted.append(fn))
    conversation_id = log.create_conversation(OWNER)
    task_id = _web_task(conversation_id)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda ch, ts: (ch, ts) == ("web", conversation_id))

    scheduler._fire_task(task_id)

    assert submitted == [] and _task()["last_outcome"] == "busy"
    assert log.read_events(conversation_id) == []


def test_a_web_tasks_run_link_is_not_a_slack_permalink():
    assert scheduler._run_link("web", "abc123", "") == ""


def test_a_refused_scheduled_run_doesnt_free_a_queued_users_turn(monkeypatch):
    """run_scheduled_turn used to take the mark of a turn queued for the same conversation
    and clear it when the scheduled run was refused, so the conversation looked idle while
    the user's turn still waited and the next message queued a second one beside it."""
    from agent import active_runs
    from web import runner

    conversation_id = log.create_conversation(OWNER)
    queued = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a, **k: queued.append(a))
    runner._submit_turn(conversation_id, OWNER, "hi", 1, [])
    assert active_runs.is_run_active("web", conversation_id)

    # The scheduler checked earlier; by now the user's turn is queued: the task is busy.
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **k: "refused")
    assert runner.run_scheduled_turn(conversation_id, OWNER, "digest", None, True, "t1") == "busy"
    assert active_runs.is_run_active("web", conversation_id)


def test_a_scheduled_run_claims_its_conversation_and_frees_it_after(monkeypatch):
    from agent import active_runs
    from web import runner

    conversation_id = log.create_conversation(OWNER)
    seen = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn",
                        lambda **k: seen.append(active_runs.is_run_active("web", conversation_id)) or "refused")
    assert runner.run_scheduled_turn(conversation_id, OWNER, "digest", None, True, "t1") == "refused"
    assert seen == [True] and not active_runs.is_run_active("web", conversation_id)
