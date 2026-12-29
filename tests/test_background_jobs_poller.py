"""agent.background_jobs_poller — the periodic check that notices a
run_background_command job finishing and reacts to it: folds it into a live
run as a steering message if one is active, otherwise starts a fresh turn
(Slack banner + real turn, or web.runner.wake_conversation)."""

import time
from unittest.mock import Mock

import pytest

from agent import background_jobs_poller as poller


def _job(**kw):
    base = {
        "job_id": "abcd1234", "channel_id": "C1", "thread_ts": "1.1",
        "user_id": "U1", "command": "npm run build", "started_at": time.time(),
    }
    base.update(kw)
    return base


@pytest.fixture(autouse=True)
def not_banned(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)


# poll_background_jobs / _poll_one

def test_a_job_that_outlived_its_turn_is_ended_without_a_status_check(monkeypatch):
    ended, unregistered = [], []
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", unregistered.append)
    monkeypatch.setattr("agent.tools.sandbox_background.end_jobs", lambda c, t, ids: ended.append((c, t, ids)))
    monkeypatch.setattr("agent.tools.sandbox_background.get_job_status",
                        lambda *a, **k: pytest.fail("a dead turn's job isn't checked"))
    poller._poll_one(_job(ends_with_turn=True))
    assert unregistered == ["abcd1234"] and ended == [("C1", "1.1", ["abcd1234"])]


def test_a_job_whose_turn_is_still_running_is_checked_as_usual(monkeypatch):
    from agent.tools import sandbox_background as bg
    monkeypatch.setattr(bg, "_live_turn_jobs", {"abcd1234"})
    monkeypatch.setattr(bg, "get_job_status", lambda *a, **k: ("EXITED", "done"))
    notified = []
    monkeypatch.setattr(poller, "_notify_finished", lambda job, output: notified.append(output))
    poller._poll_one(_job(ends_with_turn=True))
    assert notified == ["done"]



def test_poll_background_jobs_skips_still_running_jobs(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.list_jobs", lambda: [_job()])
    monkeypatch.setattr("agent.tools.sandbox_background.get_job_status", lambda *a, **k: ("RUNNING", "..."))
    notified = []
    monkeypatch.setattr(poller, "_notify_finished", lambda job, output: notified.append(job))
    poller.poll_background_jobs()
    assert notified == []


def test_poll_background_jobs_ignores_error_strings(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.list_jobs", lambda: [_job()])
    monkeypatch.setattr("agent.tools.sandbox_background.get_job_status", lambda *a, **k: "Error: gone")
    notified = []
    monkeypatch.setattr(poller, "_notify_finished", lambda job, output: notified.append(job))
    poller.poll_background_jobs()
    assert notified == []


def test_poll_background_jobs_notifies_when_finished(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.list_jobs", lambda: [_job()])
    monkeypatch.setattr("agent.tools.sandbox_background.get_job_status", lambda *a, **k: ("EXITED", "done!"))
    notified = []
    monkeypatch.setattr(poller, "_notify_finished", lambda job, output: notified.append((job["job_id"], output)))
    poller.poll_background_jobs()
    assert notified == [("abcd1234", "done!")]


def test_poll_background_jobs_one_bad_job_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.list_jobs", lambda: [_job(job_id="bad"), _job(job_id="good")])

    def fake_status(channel_id, thread_ts, job_id, tail_lines=100):
        if job_id == "bad":
            raise RuntimeError("boom")
        return ("EXITED", "ok")

    monkeypatch.setattr("agent.tools.sandbox_background.get_job_status", fake_status)
    notified = []
    monkeypatch.setattr(poller, "_notify_finished", lambda job, output: notified.append(job["job_id"]))
    poller.poll_background_jobs()
    assert notified == ["good"]


def test_poll_one_abandons_jobs_past_max_age(monkeypatch):
    unregistered = []
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", lambda job_id: unregistered.append(job_id))
    checked = []
    monkeypatch.setattr(
        "agent.tools.sandbox_background.get_job_status",
        lambda *a, **k: checked.append(a) or ("RUNNING", ""),
    )
    monkeypatch.setattr(poller, "_notify_abandoned", lambda job: None)
    old_job = _job(started_at=time.time() - poller._MAX_JOB_AGE_SECONDS - 1)
    poller._poll_one(old_job)
    assert unregistered == ["abcd1234"]
    assert checked == []  # never even checked its status — already given up


def test_an_abandoned_job_is_announced_in_its_thread(monkeypatch):
    """It used to be dropped without a word, so whoever was waiting never heard."""
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", lambda job_id: None)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    monkeypatch.setattr("agent.rfc_tags.member_error", lambda c: None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    client = Mock()
    monkeypatch.setattr(poller, "WebClient", lambda token: client)
    poller._poll_one(_job(started_at=time.time() - poller._MAX_JOB_AGE_SECONDS - 1))
    kwargs = client.chat_postMessage.call_args.kwargs
    assert kwargs["channel"] == "C1" and kwargs["thread_ts"] == "1.1"
    assert "npm run build" in kwargs["text"] and "stopped watching" in kwargs["text"]


def test_an_abandoned_job_is_folded_into_a_running_turn(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", lambda job_id: None)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: True)
    queued = []
    monkeypatch.setattr("agent.steering_store.queue_steering_message",
                        lambda c, t, text, user_id, message_ts, owner="": queued.append((text, owner)))
    poller._poll_one(_job(started_at=time.time() - poller._MAX_JOB_AGE_SECONDS - 1))
    assert "no longer tracked" in queued[0][0] and queued[0][1] == _job()["user_id"]


# _notify_finished


def test_notify_finished_queues_steering_when_a_run_is_active(monkeypatch):
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: True)
    queued = []
    monkeypatch.setattr("agent.steering_store.queue_steering_message", lambda *a, **k: queued.append((a, k)))
    submitted = []
    monkeypatch.setattr(poller._wake_executor, "submit", lambda *a: submitted.append(a))

    poller._notify_finished(_job(), "build succeeded")

    assert len(queued) == 1
    args, kwargs = queued[0]
    channel_id, thread_ts, text = args[0], args[1], args[2]
    assert (channel_id, thread_ts) == ("C1", "1.1")
    assert "abcd1234" in text
    assert "npm run build" in text
    assert "build succeeded" in text
    assert submitted == []  # no fresh turn — folded into the live one instead


def test_notify_finished_starts_a_fresh_turn_when_nothing_is_active(monkeypatch):
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    queued = []
    monkeypatch.setattr("agent.steering_store.queue_steering_message", lambda *a, **k: queued.append(a))
    submitted = []
    monkeypatch.setattr(poller._wake_executor, "submit", lambda *a: submitted.append(a))

    poller._notify_finished(_job(), "build succeeded")

    assert queued == []
    assert len(submitted) == 1
    fn, channel_id, thread_ts, user_id, job_id, command, output = submitted[0]
    assert fn is poller._wake
    assert (channel_id, thread_ts, user_id, job_id, command, output) == (
        "C1", "1.1", "U1", "abcd1234", "npm run build", "build succeeded",
    )


def test_notify_finished_skips_a_banned_owner(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: True)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    queued = []
    submitted = []
    monkeypatch.setattr("agent.steering_store.queue_steering_message", lambda *a, **k: queued.append(a))
    monkeypatch.setattr(poller._wake_executor, "submit", lambda *a: submitted.append(a))

    poller._notify_finished(_job(), "build succeeded")

    assert queued == []
    assert submitted == []


# _wake — dispatches to web or Slack by channel_id


def test_wake_dispatches_to_web_for_the_web_channel(monkeypatch):
    calls = []
    monkeypatch.setattr(poller, "_wake_web", lambda *a: calls.append(("web", a)))
    monkeypatch.setattr(poller, "_wake_slack", lambda *a: calls.append(("slack", a)))
    from web.runner import WEB_CHANNEL_ID

    poller._wake(WEB_CHANNEL_ID, "convo-1", "U1", "abcd1234", "npm run build", "done")
    assert len(calls) == 1
    assert calls[0][0] == "web"


def test_wake_uses_the_automated_sentinel_not_the_real_owner_id(monkeypatch):
    """Nobody actually sent this turn — deps.user_id must not be the job
    owner's real id, or coolton treats it as talking to them again (their
    name, their custom instructions). Applies to both web and Slack."""
    calls = []
    monkeypatch.setattr(poller, "_wake_web", lambda *a: calls.append(("web", a)))
    monkeypatch.setattr(poller, "_wake_slack", lambda *a: calls.append(("slack", a)))
    from web.runner import WEB_CHANNEL_ID

    poller._wake(WEB_CHANNEL_ID, "convo-1", "U1", "abcd1234", "npm run build", "done")
    assert calls[0][1][1] == poller.AUTOMATED_USER_ID
    assert calls[0][1][1] != "U1"

    calls.clear()
    poller._wake("C1", "1.1", "U1", "abcd1234", "npm run build", "done")
    assert calls[0][1][2] == poller.AUTOMATED_USER_ID
    assert calls[0][1][2] != "U1"


def test_wake_credits_posts_to_the_job_owner(monkeypatch):
    """The turn runs as AUTOMATED, but anything it posts is credited to
    whoever started the job (agent.attribution)."""
    calls = []
    monkeypatch.setattr(poller, "_wake_web", lambda *a: calls.append(("web", a)))
    monkeypatch.setattr(poller, "_wake_slack", lambda *a: calls.append(("slack", a)))
    from web.runner import WEB_CHANNEL_ID

    poller._wake(WEB_CHANNEL_ID, "convo-1", "U1", "abcd1234", "npm run build", "done")
    assert calls[0][1][-2:] == ("U1", "")  # owner, and no one else's words in it (steered_by)

    calls.clear()
    poller._wake("C1", "1.1", "U1", "abcd1234", "npm run build", "done")
    assert calls[0][1][-2:] == ("U1", "")


def test_wake_dispatches_to_slack_for_a_slack_channel(monkeypatch):
    calls = []
    monkeypatch.setattr(poller, "_wake_web", lambda *a: calls.append(("web", a)))
    monkeypatch.setattr(poller, "_wake_slack", lambda *a: calls.append(("slack", a)))

    poller._wake("C1", "1.1", "U1", "abcd1234", "npm run build", "done")
    assert len(calls) == 1
    assert calls[0][0] == "slack"


def test_wake_banner_says_coolton_is_resuming_and_keeps_job_details_for_the_model(monkeypatch):
    """People in the thread see that coolton is picking things back up; the job's
    command and output are coolton's own context, so only the prompt carries them."""
    calls = []
    monkeypatch.setattr(poller, "_wake_slack", lambda *a: calls.append(a))
    poller._wake("C1", "1.1", "U1", "abcd1234", "npm run build", "done")
    banner, prompt = calls[0][3], calls[0][4]
    assert "coolton" in banner and "npm run build" not in banner and "—" not in banner
    assert "npm run build" in prompt and "done" in prompt


def test_wake_web_calls_wake_conversation(monkeypatch):
    calls = []
    monkeypatch.setattr("web.runner.wake_conversation", lambda *a, **k: calls.append((a, k)))
    poller._wake_web("convo-1", "U1", "banner text", "prompt text", "U0OWNER", "U0OTHER")
    assert calls == [(("convo-1", "U1", "banner text", "prompt text", "U0OWNER"), {"steered_by": "U0OTHER"})]


def test_wake_web_swallows_errors(monkeypatch):
    monkeypatch.setattr("web.runner.wake_conversation", Mock(side_effect=RuntimeError("boom")))
    poller._wake_web("convo-1", "U1", "banner", "prompt")  # must not raise


def test_wake_slack_posts_a_banner_and_runs_a_real_turn(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    post_calls = []

    class FakeClient:
        def __init__(self, token=None):
            self.token = token

        def chat_postMessage(self, **kwargs):
            post_calls.append(kwargs)
            return {"ok": True, "ts": "999.1"}

    monkeypatch.setattr(poller, "WebClient", FakeClient)
    turn_calls = []
    monkeypatch.setattr(
        "listeners.events.turn.run_agent_turn",
        lambda **kwargs: turn_calls.append(kwargs),
    )

    poller._wake_slack("C1", "1.1", "AUTOMATED", "banner text", "prompt text", "U1")

    assert len(post_calls) == 1
    assert post_calls[0]["channel"] == "C1"
    assert post_calls[0]["thread_ts"] == "1.1"
    assert post_calls[0]["text"] == "banner text"

    assert len(turn_calls) == 1
    kwargs = turn_calls[0]
    assert kwargs["channel_id"] == "C1"
    assert kwargs["thread_ts"] == "1.1"
    assert kwargs["message_ts"] == "999.1"
    assert kwargs["user_id"] == "AUTOMATED"
    assert kwargs["on_behalf_of"] == "U1"
    assert kwargs["text"] == "prompt text"


def test_wake_slack_uses_the_banners_own_ts_when_no_thread_ts(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    class FakeClient:
        def __init__(self, token=None):
            pass

        def chat_postMessage(self, **kwargs):
            return {"ok": True, "ts": "555.1"}

    monkeypatch.setattr(poller, "WebClient", FakeClient)
    turn_calls = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **kwargs: turn_calls.append(kwargs))

    poller._wake_slack("C1", "", "U1", "banner", "prompt")

    assert turn_calls[0]["thread_ts"] == "555.1"


def test_wake_slack_without_bot_token_does_nothing(monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    called = []
    monkeypatch.setattr(poller, "WebClient", lambda **k: called.append(k))
    poller._wake_slack("C1", "1.1", "U1", "banner", "prompt")
    assert called == []


def test_wake_slack_banner_post_failure_does_not_start_a_turn(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    class FakeClient:
        def __init__(self, token=None):
            pass

        def chat_postMessage(self, **kwargs):
            raise RuntimeError("channel_not_found")

    monkeypatch.setattr(poller, "WebClient", FakeClient)
    turn_calls = []
    monkeypatch.setattr("listeners.events.turn.run_agent_turn", lambda **kwargs: turn_calls.append(kwargs))

    poller._wake_slack("C1", "1.1", "U1", "banner", "prompt")  # must not raise
    assert turn_calls == []


# A job whose sandbox is gone: lost, not finished, and no new sandbox for it


def test_polling_a_recycled_sandbox_never_creates_a_new_one(monkeypatch):
    from unittest.mock import MagicMock

    from e2b.exceptions import SandboxNotFoundException

    from agent import sandbox_helpers
    from agent.tools import sandbox_background

    monkeypatch.setattr(sandbox_helpers, "get_thread_sandbox_id", lambda c, t: "sbx-old")
    monkeypatch.setattr(sandbox_helpers, "connect_sandbox",
                        MagicMock(side_effect=SandboxNotFoundException("sandbox not found")))
    monkeypatch.setattr(sandbox_helpers, "delete_thread_sandbox_id", lambda c, t: None)
    monkeypatch.setattr(sandbox_helpers, "_forget_proxy_tokens", lambda s: None)
    create = MagicMock(side_effect=RuntimeError("Sandbox.create called"))
    monkeypatch.setattr(sandbox_helpers.Sandbox, "create", create)
    unregistered = []
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", unregistered.append)

    status, _ = sandbox_background.get_job_status("C1", "1.1", "abcd1234")

    assert not create.called
    assert status == "LOST" and unregistered == ["abcd1234"]


def _lost_job_env(monkeypatch, status_report):
    from types import SimpleNamespace

    from agent.tools import sandbox_background

    monkeypatch.setattr(sandbox_background, "get_live_sandbox", lambda c, t: (SimpleNamespace(), {}))
    monkeypatch.setattr(sandbox_background, "_status_report", status_report)
    monkeypatch.setattr(sandbox_background, "_rearm_or_pause", lambda *a, **k: None)
    unregistered, finished, lost = [], [], []
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", unregistered.append)
    monkeypatch.setattr(poller, "_notify_finished", lambda job, out: finished.append(out))
    monkeypatch.setattr(poller, "_tell_thread", lambda job, text, steering: lost.append(text))
    return unregistered, finished, lost


def test_a_job_missing_from_its_sandbox_is_reported_lost_not_finished(monkeypatch):
    unregistered, finished, lost = _lost_job_env(monkeypatch, lambda s, j, n: {
        "status": "UNKNOWN", "exit_code": None, "stdout": "", "stderr": "", "pid": ""})

    poller._poll_one(_job())

    assert finished == []
    assert unregistered == ["abcd1234"] and "npm run build" in lost[0] and "gone" in lost[0]


def test_no_answer_from_the_sandbox_is_checked_again_not_reported(monkeypatch):
    from types import SimpleNamespace

    from agent.tools import sandbox_background

    # the real script, but the sandbox printed nothing
    unregistered, finished, lost = _lost_job_env(monkeypatch, sandbox_background._status_report)
    monkeypatch.setattr(sandbox_background, "run_command",
                        lambda *a, **k: SimpleNamespace(stdout="", stderr="", exit_code=1))

    poller._poll_one(_job())

    assert finished == [] and lost == [] and unregistered == []

def test_a_deleted_web_conversation_is_never_woken_or_given_a_new_sandbox(tmp_path, monkeypatch):
    """Deleting a conversation kills its sandbox but leaves its background job
    registered: the next poll must drop the job, not provision a new sandbox,
    re-create the conversation's log and start a turn its owner can't see."""
    import os
    from unittest.mock import MagicMock, patch

    from agent import background_jobs_store
    from agent.tools import sandbox_background
    from web import conversation_log as log
    from web import runner

    monkeypatch.setattr(background_jobs_store, "BACKGROUND_JOBS_FILE", str(tmp_path / "bg.json"))
    cid = log.create_conversation("UOWNER0001", "build stuff")
    log.append_event(cid, {"type": "user_message", "text": "build it in the background"})
    background_jobs_store.register_job("abcdef12", runner.WEB_CHANNEL_ID, cid, "UOWNER0001", "make all")
    with patch("agent.sandbox_helpers.kill_thread_sandbox"):
        assert log.delete_conversation(cid)

    provisioned, submitted = [], []
    monkeypatch.setattr(sandbox_background, "get_or_create_sandbox",
                        lambda c, t: provisioned.append((c, t)) or (MagicMock(), {}))
    monkeypatch.setattr(sandbox_background, "_status_report",
                        lambda s, j, n: {"status": "UNKNOWN", "exit_code": None, "stdout": "", "stderr": "", "pid": None})
    monkeypatch.setattr(sandbox_background, "_rearm_or_pause", lambda *a, **k: None)
    monkeypatch.setattr(poller._wake_executor, "submit", lambda fn, *a, **k: fn(*a, **k))
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a, **k: submitted.append(a))

    poller.poll_background_jobs()

    assert provisioned == []
    assert submitted == []
    assert not os.path.exists(log._path(cid))
    assert background_jobs_store.list_jobs() == []


def test_a_wait_or_subagent_finishing_never_wakes_a_deleted_web_conversation(monkeypatch):
    """Waits, subagents and triggers all wake a web conversation through
    wake_conversation; a deleted one stays deleted."""
    import os
    from unittest.mock import patch

    from web import conversation_log as log
    from web import runner

    cid = log.create_conversation("UOWNER0001", "x")
    with patch("agent.sandbox_helpers.kill_thread_sandbox"):
        log.delete_conversation(cid)
    submitted = []
    monkeypatch.setattr(runner._executor, "submit", lambda fn, *a, **k: submitted.append(a))

    poller._dispatch_wake(runner.WEB_CHANNEL_ID, cid, poller.AUTOMATED_USER_ID, "banner", "prompt", "UOWNER0001")

    assert submitted == []
    assert not os.path.exists(log._path(cid))
