from unittest.mock import Mock

import pytest

from agent import scheduler
from agent.admin_alerts import MAINTAINER_ID as ADMIN_ID


@pytest.fixture
def tmp_files(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "REMINDERS_FILE", str(tmp_path / "reminders.json"))
    monkeypatch.setattr(scheduler, "SCHEDULED_TASKS_FILE", str(tmp_path / "scheduled_tasks.json"))
    monkeypatch.setattr(scheduler, "WAIT_TASKS_FILE", str(tmp_path / "wait_tasks.json"))
    return tmp_path


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def test_schedule_reminder_returns_id_and_saves(tmp_files):
    reminder_id = scheduler.schedule_reminder("U123", "C456", "buy milk", delay_seconds=60)
    assert len(reminder_id) == 8
    data = scheduler._load_reminders()
    assert len(data["reminders"]) == 1
    assert data["reminders"][0]["id"] == reminder_id
    assert data["reminders"][0]["sent"] is False
    assert data["reminders"][0]["user_id"] == "U123"


def test_get_due_reminders_only_due_and_unsent(tmp_files):
    scheduler.schedule_reminder("U1", "C1", "due now", delay_seconds=-10)
    scheduler.schedule_reminder("U2", "C2", "not due yet", delay_seconds=1000)
    due = scheduler._get_due_reminders()
    assert len(due) == 1
    assert due[0]["text"] == "due now"


def test_mark_sent_removes_from_due(tmp_files):
    rid = scheduler.schedule_reminder("U1", "C1", "ping", delay_seconds=-10)
    scheduler._mark_sent(rid)
    assert scheduler._get_due_reminders() == []


def test_a_reminder_that_fails_backs_off_then_gives_up(tmp_files, monkeypatch):
    """A failed reminder used to be retried every 30 seconds forever."""
    rid = scheduler.schedule_reminder("U1", "C1", "ping", delay_seconds=-10)
    scheduler._record_reminder_failure(rid, "ratelimited")
    assert scheduler._get_due_reminders() == []  # waits before the next try

    now = scheduler.time.time()
    monkeypatch.setattr(scheduler.time, "time", lambda: now + 3600)
    assert [r["id"] for r in scheduler._get_due_reminders()] == [rid]

    monkeypatch.setattr(scheduler.time, "time", lambda: now + 2 * 86400)
    scheduler._record_reminder_failure(rid, "ratelimited")
    assert scheduler._get_due_reminders() == []
    assert scheduler._load_reminders()["reminders"][0]["failed"] is True


def test_a_reminder_no_one_can_receive_is_given_up_on_at_once(tmp_files):
    rid = scheduler.schedule_reminder("AUTOMATED", "C1", "ping", delay_seconds=-10)
    scheduler._record_reminder_failure(rid, "channel_not_found")
    assert scheduler._load_reminders()["reminders"][0]["failed"] is True


def test_load_reminders_missing_or_corrupt(tmp_files):
    assert scheduler._load_reminders() == {"reminders": []}
    (tmp_files / "reminders.json").write_text("{broken")
    assert scheduler._load_reminders() == {"reminders": []}


def test_load_reminders_rejects_non_dict(tmp_files):
    (tmp_files / "reminders.json").write_text("[]")
    assert scheduler._load_reminders() == {"reminders": []}


def test_get_due_reminders_tolerates_a_legacy_entry_missing_fields(tmp_files):
    """A hand-edited or otherwise legacy reminders.json entry missing "sent"/
    "due_at" must not raise — _get_due_reminders runs inside the recurring
    check_reminders job with no surrounding try/except at this level, so one
    bad entry used to silently disable reminders on every run forever."""
    scheduler.schedule_reminder("U1", "C1", "normal one", delay_seconds=-10)
    data = scheduler._load_reminders()
    data["reminders"].append({"id": "legacy", "user_id": "U2", "channel_id": "C2", "text": "old"})
    scheduler._save_reminders(data)

    due = scheduler._get_due_reminders()
    assert [r["text"] for r in due] == ["normal one"]


def test_prune_sent_reminders_tolerates_a_legacy_entry_missing_fields(tmp_files):
    data = {"reminders": [{"id": "legacy", "user_id": "U2", "channel_id": "C2", "text": "old"}]}
    scheduler._prune_sent_reminders(data)  # must not raise
    assert data["reminders"] == [{"id": "legacy", "user_id": "U2", "channel_id": "C2", "text": "old"}]


# ---------------------------------------------------------------------------
# Cron validation
# ---------------------------------------------------------------------------


def test_validate_cron_valid():
    ok, err, next_run = scheduler._validate_cron("0 9 * * *", "UTC")
    assert ok is True
    assert err == ""
    assert isinstance(next_run, float)


def test_validate_cron_bad_timezone():
    ok, err, next_run = scheduler._validate_cron("0 9 * * *", "Not/AZone")
    assert ok is False
    assert "Invalid timezone" in err
    assert next_run is None


def test_validate_cron_too_frequent():
    ok, err, next_run = scheduler._validate_cron("* * * * *", "UTC")
    assert ok is False
    assert "Refusing" in err
    assert next_run is None


def test_validate_cron_half_hour_step_ok():
    ok, err, _ = scheduler._validate_cron("*/30 * * * *", "UTC")
    assert ok is True, err


# ---------------------------------------------------------------------------
# Scheduled task CRUD
# ---------------------------------------------------------------------------

OWNER = "UOWNER"
OTHER = "UOTHER"


def test_create_scheduled_task_valid(tmp_files):
    msg = scheduler.create_scheduled_task(OWNER, "C1", "1.1", "post update", "0 9 * * *", "UTC")
    assert msg.startswith("Created scheduled task ")
    tasks = scheduler._load_tasks()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["paused"] is False
    assert tasks[0]["channel_id"] == "C1"
    assert tasks[0]["next_run_at"] is not None


def test_create_scheduled_task_validation(tmp_files):
    assert "prompt is required" in scheduler.create_scheduled_task(OWNER, "C1", "1.1", "  ", "0 9 * * *")
    assert "cron expression is required" in scheduler.create_scheduled_task(OWNER, "C1", "1.1", "x", "  ")
    assert "prompt too long" in scheduler.create_scheduled_task(OWNER, "C1", "1.1", "x" * 2001, "0 9 * * *")
    assert "Invalid cron" in scheduler.create_scheduled_task(OWNER, "C1", "1.1", "x", "not-a-cron")


def test_list_scheduled_tasks_scoped_by_user(tmp_files):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    scheduler.create_scheduled_task(OTHER, "C2", "2.2", "theirs", "0 9 * * *")

    own_listing = scheduler.list_scheduled_tasks(OWNER)
    assert "mine" in own_listing
    assert "theirs" not in own_listing

    # An admin who doesn't ask to see everyone's tasks still only sees their own
    # (per the tool's own docstring: "Only admins CAN view everyone's tasks" —
    # view_all is what opts into that, not implicit admin status alone).
    admin_default_listing = scheduler.list_scheduled_tasks(ADMIN_ID)
    assert "theirs" not in admin_default_listing

    admin_listing = scheduler.list_scheduled_tasks(ADMIN_ID, view_all=True)
    assert "mine" in admin_listing
    assert "theirs" in admin_listing


def test_list_scheduled_tasks_view_all_ignored_for_non_admins(tmp_files):
    """view_all must not let a non-admin see other users' tasks — the docstring
    promises "non-admins are ignored", but the check used to be `or` instead of
    `and`, so any caller could pass view_all=True to bypass the per-user scoping."""
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    scheduler.create_scheduled_task(OTHER, "C2", "2.2", "theirs", "0 9 * * *")

    listing = scheduler.list_scheduled_tasks(OWNER, view_all=True)
    assert "mine" in listing
    assert "theirs" not in listing


def test_get_owned_task_permissions(tmp_files):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]

    task, err = scheduler._get_owned_task(OWNER, task_id)
    assert task is not None and err == ""

    _, err = scheduler._get_owned_task(OTHER, task_id)
    assert "only manage tasks you created" in err

    _, err = scheduler._get_owned_task(OWNER, "missing-id")
    assert "No scheduled task" in err


def test_pause_resume_delete(tmp_files):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]

    assert scheduler.pause_scheduled_task(OWNER, task_id) == f"Paused scheduled task {task_id}."
    assert scheduler._load_tasks()["tasks"][0]["paused"] is True

    assert scheduler.resume_scheduled_task(OWNER, task_id) == f"Resumed scheduled task {task_id}."
    assert scheduler._load_tasks()["tasks"][0]["paused"] is False

    assert scheduler.delete_scheduled_task(OWNER, task_id) == f"Deleted scheduled task {task_id}."
    assert scheduler._load_tasks()["tasks"] == []


def test_resume_actually_reregisters_the_apscheduler_job(tmp_files, monkeypatch):
    """resume_scheduled_task must re-add the job with APScheduler, not just flip
    the paused flag on disk — the resumed task otherwise stays dormant until
    the next full restart, while `resume_scheduled_task_tool` reports success."""
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]

    fake_scheduler = Mock()
    fake_scheduler.get_jobs.return_value = []
    monkeypatch.setattr(scheduler, "_scheduler", fake_scheduler)

    scheduler.pause_scheduled_task(OWNER, task_id)
    fake_scheduler.add_job.reset_mock()

    scheduler.resume_scheduled_task(OWNER, task_id)

    fake_scheduler.add_job.assert_called_once()
    call_kwargs = fake_scheduler.add_job.call_args.kwargs
    assert call_kwargs.get("id") == f"scheduled_task:{task_id}"


def test_start_scheduler_registers_fallback_cache_refresh_job(monkeypatch, tmp_files):
    """The redesigned fallback cache relies on a periodic background refresh —
    verify start_scheduler actually registers it, at the documented interval,
    with an immediate first run (next_run_time) so the cache is warm from
    process start rather than empty for the first REFRESH_INTERVAL_SECONDS."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    fake_scheduler = Mock()
    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler", lambda: fake_scheduler
    )
    monkeypatch.setattr(scheduler, "_sync_cron_jobs", lambda: None)

    scheduler.start_scheduler(app=Mock())

    from agent.fallback_cache import REFRESH_INTERVAL_SECONDS

    refresh_calls = [
        c for c in fake_scheduler.add_job.call_args_list
        if c.kwargs.get("id") == "refresh_fallback_cache"
    ]
    assert len(refresh_calls) == 1
    call = refresh_calls[0]
    assert call.kwargs.get("seconds") == REFRESH_INTERVAL_SECONDS
    assert call.kwargs.get("next_run_time") is not None


def test_start_scheduler_registers_mcp_health_refresh_job(monkeypatch, tmp_files):
    """MCP-down alerting (agent/mcp_health.py) depends on this job actually being
    registered — verify start_scheduler wires it up at the documented interval,
    with an immediate first run so a dead MCP connection is caught from process
    start rather than after the first REFRESH_INTERVAL_SECONDS."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    fake_scheduler = Mock()
    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler", lambda: fake_scheduler
    )
    monkeypatch.setattr(scheduler, "_sync_cron_jobs", lambda: None)

    scheduler.start_scheduler(app=Mock())

    from agent.mcp_health import REFRESH_INTERVAL_SECONDS

    mcp_calls = [
        c for c in fake_scheduler.add_job.call_args_list
        if c.kwargs.get("id") == "refresh_mcp_health"
    ]
    assert len(mcp_calls) == 1
    call = mcp_calls[0]
    assert call.kwargs.get("seconds") == REFRESH_INTERVAL_SECONDS
    assert call.kwargs.get("next_run_time") is not None


def test_start_scheduler_registers_background_job_polling(monkeypatch, tmp_files):
    """agent.background_jobs_poller only ever runs if this job is actually
    registered — verify start_scheduler wires it up."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    fake_scheduler = Mock()
    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler", lambda: fake_scheduler
    )
    monkeypatch.setattr(scheduler, "_sync_cron_jobs", lambda: None)

    scheduler.start_scheduler(app=Mock())

    poll_calls = [
        c for c in fake_scheduler.add_job.call_args_list
        if c.kwargs.get("id") == "poll_background_jobs"
    ]
    assert len(poll_calls) == 1
    assert poll_calls[0].kwargs.get("seconds") == 5


def test_cannot_pause_other_users_task(tmp_files):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "mine", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    assert "only manage tasks you created" in scheduler.pause_scheduled_task(OTHER, task_id)


# ---------------------------------------------------------------------------
# _format_ts
# ---------------------------------------------------------------------------


def test_format_ts_utc():
    # 2020-01-02 01:04:05 UTC
    assert scheduler._format_ts(1577927045) == "2020-01-02 01:04 UTC"


def test_format_ts_none_or_zero():
    assert scheduler._format_ts(None) == "n/a"
    assert scheduler._format_ts(0) == "n/a"


def _fake_web_client(monkeypatch, post_result=None, post_error=None):
    """Stand in for slack_sdk.WebClient in _fire_task: records chat_postMessage
    calls and returns/raises what the test wants, without a real network call."""
    calls = []

    class FakeClient:
        def __init__(self, token=None):
            self.token = token

        def chat_postMessage(self, **kwargs):
            calls.append(kwargs)
            if post_error is not None:
                raise post_error
            return post_result if post_result is not None else {"ok": True, "ts": "999.1"}

    monkeypatch.setattr(scheduler, "WebClient", FakeClient)
    return calls


def test_fire_task_posts_a_banner_and_updates_next_run(tmp_files, monkeypatch):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setattr(scheduler, "_scheduler", None)  # ensure no cron job registration
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda *a, **k: None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    calls = _fake_web_client(monkeypatch)

    scheduler._fire_task(task_id)

    assert len(calls) == 1
    assert calls[0]["channel"] == "C1"
    assert calls[0]["thread_ts"] == "1.1"
    assert "Scheduled task" in calls[0]["text"]

    task = scheduler._load_tasks()["tasks"][0]
    assert task["last_run_at"] is not None
    assert task["next_run_at"] is not None


def test_fire_task_banner_credits_its_creator_and_cant_ping_a_group(tmp_files, monkeypatch):
    """The banner repeats its creator's prompt every time it fires: a prompt with
    <!channel> would ping the channel every half hour, unattributed."""
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "<!channel> standup!", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda *a, **k: None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    calls = _fake_web_client(monkeypatch)

    scheduler._fire_task(task_id)

    assert "<!channel>" not in calls[0]["text"] and "@channel standup!" in calls[0]["text"]
    assert calls[0]["text"].endswith(f"(sent from <@{OWNER}>)")


def test_fire_task_runs_a_real_turn_threaded_off_the_banner(tmp_files, monkeypatch):
    """The bug being fixed: firing used to stop after posting the banner —
    both listeners.events.message and .app_mentioned drop every bot_id
    message, so the prompt never actually ran anything. It must now submit a
    real turn to the task executor."""
    scheduler.create_scheduled_task(OWNER, "C1", "", "do the thing", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _fake_web_client(monkeypatch, post_result={"ok": True, "ts": "555.1"})

    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: submitted.append((fn, a, k)))

    scheduler._fire_task(task_id)

    assert len(submitted) == 1
    fn, args, kwargs = submitted[0]
    assert fn is scheduler._run_scheduled_turn
    assert kwargs == {"task_id": task_id}  # so the run's outcome is saved on its task
    client, channel_id, thread_ts, message_ts, user_id, prompt = args
    assert channel_id == "C1"
    # No origin thread_ts was given, so the banner's own ts starts the thread.
    assert thread_ts == "555.1"
    assert message_ts == "555.1"
    assert user_id == OWNER
    assert prompt == "do the thing"


def test_fire_task_uses_the_origin_thread_ts_when_the_task_has_one(tmp_files, monkeypatch):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _fake_web_client(monkeypatch, post_result={"ok": True, "ts": "555.1"})

    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: submitted.append((fn, a)))

    scheduler._fire_task(task_id)

    _, args = submitted[0]
    assert args[2] == "1.1"  # thread_ts: the task's own origin thread, not the banner's ts


def test_fire_task_no_advance_and_no_turn_when_the_banner_post_fails(tmp_files, monkeypatch):
    from slack_sdk.errors import SlackApiError

    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _fake_web_client(monkeypatch, post_error=SlackApiError("not_in_channel", {"ok": False, "error": "not_in_channel"}))

    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda *a, **k: submitted.append(a))

    scheduler._fire_task(task_id)

    task = scheduler._load_tasks()["tasks"][0]
    assert task["last_run_at"] is None
    assert submitted == []


def test_fire_task_banned_owner_is_skipped_entirely(tmp_files, monkeypatch):
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == OWNER)
    calls = _fake_web_client(monkeypatch)

    scheduler._fire_task(task_id)

    assert calls == []
    task = scheduler._load_tasks()["tasks"][0]
    assert task["last_run_at"] is None


def test_fire_task_missing_task_is_noop(tmp_files):
    scheduler._fire_task("does-not-exist")  # should not raise


def test_create_scheduled_task_enforces_the_per_user_cap(tmp_files):
    for i in range(scheduler.MAX_TASKS_PER_USER):
        msg = scheduler.create_scheduled_task(OWNER, "C1", "1.1", f"task {i}", "0 9 * * *")
        assert msg.startswith("Created scheduled task ")

    msg = scheduler.create_scheduled_task(OWNER, "C1", "1.1", "one too many", "0 9 * * *")
    assert f"you already have {scheduler.MAX_TASKS_PER_USER}" in msg
    assert len(scheduler._load_tasks()["tasks"]) == scheduler.MAX_TASKS_PER_USER

    # Cap is per-user — a different user is unaffected.
    other_msg = scheduler.create_scheduled_task(OTHER, "C1", "1.1", "theirs", "0 9 * * *")
    assert other_msg.startswith("Created scheduled task ")


# ---------------------------------------------------------------------------
# One-off waits — a short "pause this conversation and resume it later"
# distinct from create_scheduled_task (recurring) and schedule_reminder
# (a static DM with no further reasoning).
# ---------------------------------------------------------------------------


def test_create_wait_returns_id_and_saves(tmp_files):
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "the build to finish", 60)
    assert len(wait_id) == 8
    data = scheduler._load_waits()
    assert len(data["waits"]) == 1
    assert data["waits"][0]["id"] == wait_id
    assert data["waits"][0]["reason"] == "the build to finish"
    assert data["waits"][0]["fired"] is False


def test_create_wait_rejects_non_positive_seconds(tmp_files):
    assert scheduler.create_wait(OWNER, "C1", "1.1", "reason", 0).startswith("Error:")
    assert scheduler.create_wait(OWNER, "C1", "1.1", "reason", -5).startswith("Error:")
    assert scheduler._load_waits()["waits"] == []


def test_create_wait_rejects_too_long_a_delay(tmp_files):
    msg = scheduler.create_wait(OWNER, "C1", "1.1", "reason", scheduler.MAX_WAIT_SECONDS + 1)
    assert msg.startswith("Error:")
    assert "schedule_reminder" in msg
    assert "create_scheduled_task" in msg
    assert scheduler._load_waits()["waits"] == []


def test_create_wait_allows_exactly_the_max(tmp_files):
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", scheduler.MAX_WAIT_SECONDS)
    assert len(wait_id) == 8


def test_create_wait_rejects_empty_reason(tmp_files):
    assert scheduler.create_wait(OWNER, "C1", "1.1", "  ", 60).startswith("Error:")
    assert scheduler.create_wait(OWNER, "C1", "1.1", "", 60).startswith("Error:")


def test_create_wait_registers_an_apscheduler_date_job(tmp_files, monkeypatch):
    fake_scheduler = Mock()
    monkeypatch.setattr(scheduler, "_scheduler", fake_scheduler)

    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)

    fake_scheduler.add_job.assert_called_once()
    call = fake_scheduler.add_job.call_args
    assert call.args[0] is scheduler._fire_wait
    assert call.args[1] == "date"
    assert call.kwargs.get("id") == f"wait:{wait_id}"
    assert call.kwargs.get("args") == [wait_id]
    assert call.kwargs.get("misfire_grace_time") is None


def test_fire_wait_missing_or_already_fired_is_a_noop(tmp_files, monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    submitted = []
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: submitted.append(a))

    scheduler._fire_wait("does-not-exist")  # must not raise

    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)
    scheduler._fire_wait(wait_id)
    assert scheduler._load_waits()["waits"][0]["fired"] is True
    assert len(submitted) == 1
    # Firing again (e.g. a duplicate APScheduler trigger) must not re-dispatch.
    scheduler._fire_wait(wait_id)
    assert len(submitted) == 1


def test_fire_wait_marks_fired_before_dispatching(tmp_files, monkeypatch):
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: None)
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)

    scheduler._fire_wait(wait_id)

    assert scheduler._load_waits()["waits"][0]["fired"] is True


def test_fire_wait_banned_owner_is_skipped_entirely(tmp_files, monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: True)
    submitted = []
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: submitted.append(a))
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)

    scheduler._fire_wait(wait_id)

    assert submitted == []


def test_fire_wait_steers_into_an_active_run_instead_of_starting_a_new_one(tmp_files, monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: True)
    queued = []
    monkeypatch.setattr("agent.steering_store.queue_steering_message", lambda *a, **k: queued.append((a, k)))
    submitted = []
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: submitted.append(a))
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "the deploy", 60)

    scheduler._fire_wait(wait_id)

    assert submitted == []
    assert len(queued) == 1
    args, kwargs = queued[0]
    assert args[0] == "C1"
    assert args[1] == "1.1"
    assert "the deploy" in args[2]
    assert kwargs.get("user_id") == ""


def test_fire_wait_dispatches_a_wake_when_nothing_is_active(tmp_files, monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    submitted = []
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: submitted.append(a))
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "the deploy", 60)

    scheduler._fire_wait(wait_id)

    assert len(submitted) == 1
    from agent.background_jobs_poller import AUTOMATED_USER_ID, _dispatch_wake
    fn, channel_id, thread_ts, user_id, banner, prompt, owner_id = submitted[0]
    assert fn is _dispatch_wake
    assert channel_id == "C1"
    assert thread_ts == "1.1"
    assert user_id == AUTOMATED_USER_ID
    # Posts from the wake-up turn are credited to whoever started the wait.
    assert owner_id == OWNER
    assert "the deploy" not in banner  # the reason is coolton's note to itself
    assert "the deploy" in prompt


def test_sync_wait_jobs_reregisters_unfired_waits_on_restart(tmp_files, monkeypatch):
    scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)
    fake_scheduler = Mock()
    monkeypatch.setattr(scheduler, "_scheduler", fake_scheduler)

    scheduler._sync_wait_jobs()

    fake_scheduler.add_job.assert_called_once()
    assert fake_scheduler.add_job.call_args.kwargs.get("misfire_grace_time") is None


def test_sync_wait_jobs_skips_already_fired_waits(tmp_files, monkeypatch):
    wait_id = scheduler.create_wait(OWNER, "C1", "1.1", "reason", 60)
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    monkeypatch.setattr("agent.background_jobs_poller._wake_executor.submit", lambda *a: None)
    scheduler._fire_wait(wait_id)

    fake_scheduler = Mock()
    monkeypatch.setattr(scheduler, "_scheduler", fake_scheduler)
    scheduler._sync_wait_jobs()

    fake_scheduler.add_job.assert_not_called()


def test_start_scheduler_syncs_wait_jobs(monkeypatch, tmp_files):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    fake_scheduler = Mock()
    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler", lambda: fake_scheduler
    )
    monkeypatch.setattr(scheduler, "_sync_cron_jobs", lambda: None)
    synced = []
    monkeypatch.setattr(scheduler, "_sync_wait_jobs", lambda: synced.append(True))

    scheduler.start_scheduler(app=Mock())

    assert synced == [True]


def test_people_see_and_cancel_only_their_own_reminders(tmp_files):
    mine = scheduler.schedule_reminder("U1", "C1", "stretch", 600)
    scheduler.schedule_reminder("U2", "C1", "theirs", 60)
    mine_id = next(r["id"] for r in scheduler.user_reminders("U1"))
    assert [r["text"] for r in scheduler.user_reminders("U1")] == ["stretch"]
    assert scheduler.cancel_reminder("U2", mine_id).startswith("Error")
    assert scheduler.cancel_reminder("U1", mine_id).startswith("Cancelled")
    assert scheduler.user_reminders("U1") == []
    assert [r["text"] for r in scheduler.user_reminders("U2")] == ["theirs"]
    assert mine  # schedule_reminder answered


def test_user_tasks_lists_only_their_own(tmp_files):
    scheduler.create_scheduled_task("U1", "C1", "", "post the standup", "0 9 * * 1-5", "UTC")
    scheduler.create_scheduled_task("U2", "C1", "", "theirs", "0 9 * * *", "UTC")
    tasks = scheduler.user_tasks("U1")
    assert [t["prompt"] for t in tasks] == ["post the standup"]
    assert tasks[0]["paused"] is False and tasks[0]["cron"] == "0 9 * * 1-5"


# ---------------------------------------------------------------------------
# Run controls: outcomes, the failure streak that pauses a task, Run now
# ---------------------------------------------------------------------------


@pytest.fixture
def one_task(tmp_files, monkeypatch):
    """A task with its cron job registered on a fake APScheduler, and a turn whose
    outcome each test picks (run_agent_turn is stubbed: no model, no Slack)."""
    fake_scheduler = Mock()
    fake_scheduler.get_jobs.return_value = []
    monkeypatch.setattr(scheduler, "_scheduler", fake_scheduler)
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "check the deploy", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    outcomes = []
    import listeners.events.turn as turn
    import thread_context
    monkeypatch.setattr(turn, "run_agent_turn", lambda **kw: outcomes.pop(0))
    monkeypatch.setattr(thread_context.conversation_store, "get_history", lambda *a: [])
    client = Mock()
    return task_id, outcomes, client, fake_scheduler


def _run(client, task_id, outcome, outcomes):
    outcomes.append(outcome)
    scheduler._run_scheduled_turn(client, "C1", "1.1", "2.2", OWNER, "check the deploy", task_id=task_id)


def _dms(client):
    return [c.kwargs for c in client.chat_postMessage.call_args_list if c.kwargs.get("channel") == OWNER]


def test_three_failed_runs_in_a_row_pause_the_task_and_dm_its_owner_once(one_task):
    task_id, outcomes, client, fake_scheduler = one_task
    error = "error::warning: something went wrong on coolton's side (KeyError), so this turn stopped."

    _run(client, task_id, error, outcomes)
    _run(client, task_id, error, outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["consecutive_failures"] == 2 and task["paused"] is False and _dms(client) == []

    fake_scheduler.remove_job.reset_mock()
    _run(client, task_id, error, outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["paused"] is True and task["consecutive_failures"] == 3
    assert task["last_error"].startswith("something went wrong on coolton's side")  # emoji dropped
    fake_scheduler.remove_job.assert_called_with(f"scheduled_task:{task_id}")
    dms = _dms(client)
    assert len(dms) == 1
    assert "3 failed runs in a row" in dms[0]["text"] and "check the deploy" in dms[0]["text"]
    assert "something went wrong on coolton's side (KeyError)" in dms[0]["text"]

    # A fourth failure (a Run now on the paused task) doesn't DM again.
    _run(client, task_id, error, outcomes)
    assert len(_dms(client)) == 1


def test_a_good_run_in_between_resets_the_streak(one_task):
    task_id, outcomes, client, _ = one_task
    for outcome in ("error:x", "error:x", "ok", "error:x", "error:x"):
        _run(client, task_id, outcome, outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["paused"] is False and task["consecutive_failures"] == 2 and _dms(client) == []

    # A run that skipped (nothing to say) went fine too.
    _run(client, task_id, "skipped", outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["consecutive_failures"] == 0 and "last_error" not in task


def test_running_out_of_budget_is_not_the_tasks_failure(one_task):
    """The owner's daily budget ran out: that says nothing about the task, so it
    neither counts toward the pause nor wipes the streak."""
    task_id, outcomes, client, _ = one_task
    for outcome in ("error:x", "error:x", "over_budget", "over_budget", "over_budget"):
        _run(client, task_id, outcome, outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["paused"] is False and task["consecutive_failures"] == 2
    assert task["last_outcome"] == "over_budget"

    _run(client, task_id, "error:x", outcomes)
    assert scheduler._load_tasks()["tasks"][0]["paused"] is True


def test_a_turn_that_raises_counts_as_a_failure(one_task, monkeypatch):
    task_id, _, client, _ = one_task
    import listeners.events.turn as turn

    def boom(**kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(turn, "run_agent_turn", boom)
    scheduler._run_scheduled_turn(client, "C1", "1.1", "2.2", OWNER, "x", task_id=task_id)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["consecutive_failures"] == 1 and task["last_error"] == "RuntimeError"


def test_a_failed_banner_post_counts_as_a_failure(tmp_files, monkeypatch):
    from slack_sdk.errors import SlackApiError

    monkeypatch.setattr(scheduler, "_scheduler", None)
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _fake_web_client(monkeypatch, post_error=SlackApiError("not_in_channel", {"ok": False, "error": "not_in_channel"}))

    scheduler._fire_task(task_id)

    task = scheduler._load_tasks()["tasks"][0]
    assert task["consecutive_failures"] == 1 and "not_in_channel" in task["last_error"]


def test_resuming_a_task_clears_its_failure_streak(one_task):
    task_id, outcomes, client, _ = one_task
    for _ in range(3):
        _run(client, task_id, "error:x", outcomes)
    assert scheduler._load_tasks()["tasks"][0]["paused"] is True

    scheduler.resume_scheduled_task(OWNER, task_id)

    task = scheduler._load_tasks()["tasks"][0]
    assert task["paused"] is False and task["consecutive_failures"] == 0


def test_user_tasks_shows_the_last_run_its_link_and_the_streak(one_task):
    task_id, outcomes, client, _ = one_task
    _run(client, task_id, "error:the thing broke", outcomes)
    [t] = scheduler.user_tasks(OWNER)
    assert t["consecutive_failures"] == 1 and t["last_error"] == "the thing broke"
    assert t["last_outcome"] == "error"
    assert t["last_run_link"] == "https://slack.com/archives/C1/p22?thread_ts=1.1&cid=C1"


def test_run_link_points_at_a_thread_root_directly():
    assert scheduler._run_link("C1", "1700000000.000100", "1700000000.000100") == \
        "https://slack.com/archives/C1/p1700000000000100"
    assert scheduler._run_link("C1", "", "") == ""


@pytest.fixture
def run_now(tmp_files, monkeypatch):
    monkeypatch.setattr(scheduler, "_scheduler", None)
    scheduler.create_scheduled_task(OWNER, "C1", "1.1", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    submitted = []
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: submitted.append((fn, a, k)))
    return task_id, submitted


def test_run_now_is_only_for_the_tasks_owner(run_now):
    task_id, submitted = run_now
    assert scheduler.run_scheduled_task_now(OTHER, task_id).startswith("Error: You can only manage")
    assert submitted == []


def test_run_now_fires_the_task_once(run_now):
    task_id, submitted = run_now
    assert scheduler.run_scheduled_task_now(OWNER, task_id) == f"Running scheduled task {task_id} now."
    assert submitted == [(scheduler._fire_task, (task_id,), {"force": True})]

    # A second click straight after is refused, before the run has even posted.
    assert "less than 5 minutes ago" in scheduler.run_scheduled_task_now(OWNER, task_id)
    assert len(submitted) == 1


def test_run_now_is_refused_within_five_minutes_of_the_last_run(run_now, monkeypatch):
    task_id, submitted = run_now
    data = scheduler._load_tasks()
    data["tasks"][0]["last_run_at"] = scheduler.time.time() - 60
    scheduler._save_tasks(data)

    assert scheduler.run_scheduled_task_now(OWNER, task_id).startswith("Error: that task ran less than 5 minutes ago")

    data["tasks"][0]["last_run_at"] = scheduler.time.time() - 6 * 60
    scheduler._save_tasks(data)
    assert scheduler.run_scheduled_task_now(OWNER, task_id).startswith("Running")
    assert len(submitted) == 1


def test_run_now_is_refused_while_the_task_is_running(run_now):
    from agent import active_runs

    task_id, submitted = run_now
    started = scheduler.time.time()
    active_runs.mark_run_started("C1", "1.1", started)
    try:
        assert scheduler.run_scheduled_task_now(OWNER, task_id) == "Error: that task is running right now."
    finally:
        active_runs.mark_run_finished("C1", "1.1", started)
    assert submitted == []


def test_run_now_runs_a_paused_task_and_leaves_it_paused(run_now, monkeypatch):
    task_id, _ = run_now
    scheduler.pause_scheduled_task(OWNER, task_id)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    calls = _fake_web_client(monkeypatch)

    scheduler._fire_task(task_id)  # the cron path skips a paused task
    assert calls == []

    scheduler._fire_task(task_id, force=True)  # Run now's path
    assert len(calls) == 1 and "Scheduled task" in calls[0]["text"]
    assert scheduler._load_tasks()["tasks"][0]["paused"] is True


def test_an_outage_neither_counts_nor_resets_the_streak(one_task):
    """No AI model answered: every task fails at once, through no fault of its own.
    Counting it would pause everyone's tasks (and DM every owner) in one outage."""
    task_id, outcomes, client, _ = one_task
    for outcome in ("error:x", "error:x", "unavailable", "unavailable", "unavailable"):
        _run(client, task_id, outcome, outcomes)
    task = scheduler._load_tasks()["tasks"][0]
    assert task["paused"] is False and task["consecutive_failures"] == 2 and _dms(client) == []
    assert task["last_outcome"] == "unavailable"


def test_the_pause_dm_quotes_the_whole_prompt_and_pings_no_one(one_task):
    task_id, outcomes, client, _ = one_task
    data = scheduler._load_tasks()
    data["tasks"][0]["prompt"] = "check the deploy\n<!channel> if it's down"
    scheduler._save_tasks(data)
    for _ in range(3):
        _run(client, task_id, "error:x", outcomes)
    [dm] = _dms(client)
    assert "> check the deploy @channel if it's down\n" in dm["text"]
    assert "<!channel>" not in dm["text"]


def test_a_run_saves_its_thread_when_it_starts(tmp_files, monkeypatch):
    """So Run now sees a run still going in a thread the banner just started (and
    App Home links it), not only once the turn has ended."""
    from agent import active_runs

    monkeypatch.setattr(scheduler, "_scheduler", None)
    scheduler.create_scheduled_task(OWNER, "C1", "", "daily", "0 9 * * *")
    task_id = scheduler._load_tasks()["tasks"][0]["id"]
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    _fake_web_client(monkeypatch, post_result={"ok": True, "ts": "555.1"})
    monkeypatch.setattr(scheduler._task_executor, "submit", lambda fn, *a, **k: None)

    scheduler._fire_task(task_id)

    [t] = scheduler.user_tasks(OWNER)
    assert t["last_run_link"] == "https://slack.com/archives/C1/p5551"
    data = scheduler._load_tasks()
    data["tasks"][0]["last_run_at"] = scheduler.time.time() - 10 * 60  # past the cooldown
    scheduler._save_tasks(data)
    started = scheduler.time.time()
    active_runs.mark_run_started("C1", "555.1", started)
    try:
        assert scheduler.run_scheduled_task_now(OWNER, task_id) == "Error: that task is running right now."
    finally:
        active_runs.mark_run_finished("C1", "555.1", started)


def test_run_now_says_why_a_task_wont_run(run_now, monkeypatch):
    from agent import rfc_tags

    task_id, submitted = run_now
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == OWNER)
    assert "banned" in scheduler.run_scheduled_task_now(OWNER, task_id)

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agents-as-members--!"}, "purpose": {"value": ""}}
    assert "no-agents-as-members" in scheduler.run_scheduled_task_now(OWNER, task_id)
    assert submitted == []
