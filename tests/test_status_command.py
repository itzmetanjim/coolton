"""!status: what coolton has going in a thread, answered ephemerally without steering."""
import time
import types
from unittest.mock import Mock, patch

import pytest

from agent import active_runs, background_jobs_store, background_subagents, rfc_tags, scheduler, thread_activity, triggers
from agent.json_file import save_json
from listeners.commands import help_text, parse_command, status_text
from listeners.events.app_mentioned import handle_app_mentioned
from listeners.events.message import handle_message

# Real time, so the stores' own clocks (a run goes stale after 6 hours, a trigger expires)
# agree with the one thread_activity is given.
NOW = float(int(time.time()))
LINK = "https://hackclub.slack.com/archives/C9/p1700000000000100"


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(background_jobs_store, "BACKGROUND_JOBS_FILE", str(tmp_path / "background_jobs.json"))
    monkeypatch.setattr(scheduler, "SCHEDULED_TASKS_FILE", str(tmp_path / "scheduled_tasks.json"))
    monkeypatch.setattr(scheduler, "WAIT_TASKS_FILE", str(tmp_path / "wait_tasks.json"))
    monkeypatch.setattr(scheduler, "_scheduler", None)
    # Ages are worked out against a fixed clock.
    monkeypatch.setattr(thread_activity, "time", types.SimpleNamespace(time=lambda: NOW))
    background_subagents._running.clear()
    active_runs._active_since.clear()
    yield
    background_subagents._running.clear()
    active_runs._active_since.clear()


def _job(job_id, channel, thread, owner, command, started_at):
    jobs = background_jobs_store.list_jobs()
    jobs.append({"job_id": job_id, "channel_id": channel, "thread_ts": thread, "user_id": owner,
                 "command": command, "started_at": started_at})
    save_json(background_jobs_store.BACKGROUND_JOBS_FILE, {"jobs": jobs})


def _subagent(job_id, channel, thread, owner, task, started_at, target="research"):
    background_subagents._running[job_id] = {"channel_id": channel, "thread_ts": thread, "target": target,
                                             "task": task, "owner": owner, "started_at": started_at}


def _trigger(trigger_id, owner, origin_thread, prompt):
    save_json(triggers.TRIGGERS_FILE, {"triggers": triggers._load() + [{
        "id": trigger_id, "user_id": owner, "channel_id": "C9", "message_ts": "1700000000.000100",
        "kind": "reactions", "emoji": "+1", "count": 5, "prompt": prompt, "origin_channel": "C1",
        "origin_thread": origin_thread, "link": LINK, "created_at": NOW, "expires_at": NOW + 86400}]})


def _wait(owner, thread, reason, fire_at):
    save_json(scheduler.WAIT_TASKS_FILE, {"waits": scheduler._load_waits()["waits"] + [{
        "id": reason[:8], "user_id": owner, "channel_id": "C1", "thread_ts": thread, "reason": reason,
        "seconds": 600, "fire_at": fire_at, "fired": False}]})


def _task(owner, thread, prompt):
    save_json(scheduler.SCHEDULED_TASKS_FILE, {"tasks": scheduler._load_tasks()["tasks"] + [{
        "id": prompt[:8], "user_id": owner, "channel_id": "C1", "thread_ts": thread, "prompt": prompt,
        "cron": "0 9 * * 1", "timezone": "UTC", "paused": False, "created_at": NOW,
        "last_run_at": None, "next_run_at": NOW + 2 * 3600}]})


def test_parses_only_as_the_whole_message():
    assert parse_command("<@BOT1> !status", "BOT1") == "!status"
    assert parse_command("!status") == "!status"
    assert parse_command("<@BOT1> what's the !status of the build?", "BOT1") is None
    assert "`!status`" in help_text()


def test_lists_each_kind_of_work_in_the_thread_with_its_age():
    active_runs.mark_run_started("C1", "5.5", NOW - 200)
    _subagent("s1", "C1", "5.5", "U1", "find every YSWS program open in December", NOW - 75)
    _job("j1", "C1", "5.5", "U1", "npm run build", NOW - 3725)
    _wait("U1", "5.5", "checking the deploy", NOW + 600)
    _task("U1", "5.5", "post the weekly summary")
    _trigger("t1", "U1", "5.5", "open the PR")

    text = status_text("C1", "5.5", "U1")

    assert "working on a reply, for 3m 20s" in text
    assert "background subagent (research), running 1m 15s: find every YSWS program open in December" in text
    assert "sandbox command, running 1h 2m: `npm run build`" in text
    assert "waiting, picks this back up in 10m" in text
    assert "scheduled task `0 9 * * 1` (UTC), next in 2h: post the weekly summary" in text
    assert f"trigger: when <{LINK}|that message> gets 5 :+1: reactions: open the PR" in text
    assert "*your coolton usage today*" in text  # the asker's own budget follows


def test_other_threads_work_is_left_out():
    active_runs.mark_run_started("C1", "6.6", NOW - 10)
    _subagent("s1", "C1", "6.6", "U1", "elsewhere task", NOW - 5)
    _job("j1", "C1", "6.6", "U1", "make elsewhere", NOW - 5)
    _wait("U1", "6.6", "elsewhere wait", NOW + 60)
    _task("U1", "6.6", "elsewhere prompt")
    _trigger("t1", "U1", "6.6", "elsewhere trigger")

    text = status_text("C1", "5.5", "U1")

    assert "elsewhere" not in text
    assert "no reply in progress" in text


def test_other_peoples_words_show_only_whose_they_are():
    _subagent("s1", "C1", "5.5", "U2", "summarise U2's private notes", NOW - 30)
    _job("j1", "C1", "5.5", "U2", "curl -H 'token: abc' example.com", NOW - 30)
    _task("U2", "5.5", "secret weekly prompt")
    _trigger("t1", "U2", "5.5", "secret trigger prompt")
    _wait("U2", "5.5", "coolton's own wait reason", NOW + 60)

    text = status_text("C1", "5.5", "U1")

    for private in ("private notes", "curl", "secret weekly", "secret trigger", "wait reason"):
        assert private not in text
    assert "background subagent (research), running 30s, started for <@U2>" in text
    assert "sandbox command, running 30s, started for <@U2>" in text
    assert "next in 2h, <@U2>'s" in text
    assert "reactions, <@U2>'s" in text
    assert "waiting, picks this back up in 1m" in text


def test_long_own_text_is_cut_short():
    _subagent("s1", "C1", "5.5", "U1", "x" * 500, NOW - 30)
    line = next(ln for ln in status_text("C1", "5.5", "U1").splitlines() if "subagent" in ln)
    assert line.endswith("x" * (thread_activity.TEXT_LIMIT - 3) + "...")


def test_following_and_rfc_rules_are_reported():
    from agent.leave_thread_store import join_thread

    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agent-reads--!"}}
    assert "not following this thread" in status_text("C1", "5.5", "U1")
    join_thread("C1", "5.5")
    text = status_text("C1", "5.5", "U1")
    assert "i'm following this thread" in text
    assert "RFC 2i rules here: `no-agent-reads`" in text
    rfc_tags.TEST_CHANNELS["C2"] = {"topic": {"value": "just a channel"}}
    assert "RFC 2i" not in status_text("C2", "5.5", "U1")  # no rules, no line


def test_a_store_that_fails_is_named_and_the_rest_still_shows(monkeypatch):
    active_runs.mark_run_started("C1", "5.5", NOW - 5)
    monkeypatch.setattr(triggers, "in_thread", Mock(side_effect=OSError("disk")))
    text = status_text("C1", "5.5", "U1")
    assert "working on a reply, for 5s" in text
    assert "couldn't check triggers right now" in text


def test_mention_answers_ephemerally_in_the_thread_and_doesnt_steer_the_run():
    active_runs.mark_run_started("C123", "1.1", NOW - 42)
    client, context = Mock(), Mock(channel_id="C123", user_id="U1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.queue_steering_message") as steer, \
         patch.dict("os.environ", {"COOLTON_BOT_ID": "BOT1"}):
        handle_app_mentioned(client=client, context=context, logger=Mock(), say=Mock(), say_stream=Mock(),
                             set_status=None, event={"type": "app_mention", "text": "<@BOT1> !status",
                                                     "ts": "2.2", "thread_ts": "1.1", "channel": "C123"})
    run_turn.assert_not_called()
    steer.assert_not_called()
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert (kwargs["channel"], kwargs["user"], kwargs["thread_ts"]) == ("C123", "U1", "1.1")
    assert "working on a reply, for 42s" in kwargs["text"]


def test_top_level_dm_status_covers_every_thread_of_the_dm():
    active_runs.mark_run_started("D1", "1.1", NOW - 60)
    _job("j1", "D1", "2.2", "U1", "pytest", NOW - 30)
    _job("j2", "D2", "2.2", "U1", "someone else's dm", NOW - 30)
    client, context = Mock(), Mock(channel_id="D1", user_id="U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.queue_steering_message") as steer:
        handle_message(client, context, {"type": "message", "text": "!status", "ts": "3.3", "channel_type": "im"},
                       Mock(), Mock(), Mock(), None)
    run_turn.assert_not_called()
    steer.assert_not_called()
    kwargs = client.chat_postEphemeral.call_args.kwargs
    text = kwargs["text"]
    assert kwargs["thread_ts"] is None  # at the DM's top level, not in a thread of the !status
    assert "in this DM" in text
    assert "working on a reply, for 1m" in text
    assert "`pytest`" in text and "someone else" not in text


def test_dm_thread_status_covers_only_that_thread():
    _job("j1", "D1", "1.1", "U1", "pytest", NOW - 30)
    _job("j2", "D1", "2.2", "U1", "make other", NOW - 30)
    client, context = Mock(), Mock(channel_id="D1", user_id="U1")
    with patch("listeners.events.message.run_agent_turn"):
        handle_message(client, context, {"type": "message", "text": "!status", "ts": "3.3", "thread_ts": "1.1",
                                         "channel_type": "im"}, Mock(), Mock(), Mock(), None)
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert kwargs["thread_ts"] == "1.1"  # answered in the thread it's about
    assert "in this thread" in kwargs["text"] and "`pytest`" in kwargs["text"] and "make other" not in kwargs["text"]


@pytest.mark.parametrize("seconds,expected", [(0, "0s"), (45, "45s"), (60, "1m"), (192, "3m 12s"),
                                              (3605, "1h"), (7500, "2h 5m"), (97200, "1d 3h"), (-5, "0s")])
def test_ago(seconds, expected):
    assert thread_activity.ago(seconds) == expected


def test_a_thread_under_no_agent_thread_subscriptions_isnt_reported_as_followed():
    from agent.leave_thread_store import join_thread

    join_thread("C1", "5.5")
    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agent-thread-subscriptions--!"}}
    rfc_tags.forget("C1")  # the tag landed after coolton joined
    text = status_text("C1", "5.5", "U1")
    assert "not following this thread" in text and "i'm following" not in text


def test_work_from_an_automated_turn_has_no_broken_mention():
    _job("j1", "C1", "5.5", "AUTOMATED", "make nightly", NOW - 30)
    _task("AUTOMATED", "5.5", "nightly prompt")
    text = status_text("C1", "5.5", "U1")
    assert "<@AUTOMATED>" not in text and "<@>" not in text and "make nightly" not in text
    assert "sandbox command, running 30s\n" in text + "\n"


def test_a_command_waited_on_before_going_to_the_background_keeps_its_start_time():
    background_jobs_store.register_job("j1", "C1", "5.5", "U1", "sleep 999", started_at=NOW - 300)
    assert "sandbox command, running 5m: `sleep 999`" in status_text("C1", "5.5", "U1")


def test_a_code_channels_channel_level_status_isnt_answered_under_no_agents_as_members(monkeypatch):
    monkeypatch.setattr("listeners.events.message.is_code_channel", lambda c: True)
    left = Mock()
    monkeypatch.setattr(rfc_tags, "leave", left)
    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agents-as-members--!"}}
    client, context = Mock(), Mock(channel_id="C1", user_id="U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        handle_message(client, context, {"type": "message", "text": "!status", "ts": "3.3", "channel": "C1",
                                         "channel_type": "channel"}, Mock(), Mock(), Mock(), None)
    run_turn.assert_not_called()
    client.chat_postEphemeral.assert_not_called()
    left.assert_called_once_with("C1")


def test_a_code_channels_channel_level_status_is_answered_there(monkeypatch):
    monkeypatch.setattr("listeners.events.message.is_code_channel", lambda c: True)
    active_runs.mark_run_started("C1", "", NOW - 15)
    client, context = Mock(), Mock(channel_id="C1", user_id="U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        handle_message(client, context, {"type": "message", "text": "!status", "ts": "3.3", "channel": "C1",
                                         "channel_type": "channel"}, Mock(), Mock(), Mock(), None)
    run_turn.assert_not_called()
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert kwargs["thread_ts"] is None
    assert "working on a reply, for 15s" in kwargs["text"] and "i answer every message here" in kwargs["text"]


def test_someone_elses_trigger_cant_put_their_own_link_text_or_mentions_in_front_of_you():
    save_json(triggers.TRIGGERS_FILE, {"triggers": [{
        "id": "t1", "user_id": "U2", "channel_id": "C9", "message_ts": "1700000000.000100",
        "kind": "reactions", "emoji": "<https://evil.example|x>", "count": 5, "prompt": "p",
        "origin_channel": "C1", "origin_thread": "5.5", "link": LINK + "?x=|click here for free stuff",
        "created_at": NOW, "expires_at": NOW + 86400}]})
    line = next(ln for ln in status_text("C1", "5.5", "U1").splitlines() if "trigger" in ln)
    # The only Slack markup left is the owner's mention.
    assert line.replace("<@U2>", "").count("<") == 0 and line.replace("<@U2>", "").count(">") == 0
    assert line.startswith("• trigger: when a message gets 5 :") and line.endswith(", <@U2>'s")


def test_a_scheduled_task_whose_run_was_missed_doesnt_claim_its_next_run_is_now():
    _task("U1", "5.5", "post the weekly summary")
    data = scheduler._load_tasks()
    data["tasks"][0]["next_run_at"] = NOW - 3600
    save_json(scheduler.SCHEDULED_TASKS_FILE, data)
    assert "scheduled task `0 9 * * 1` (UTC), scheduled: post the weekly summary" in status_text("C1", "5.5", "U1")


def test_a_channel_watch_is_listed_as_watching_its_channel_not_one_message():
    save_json(triggers.TRIGGERS_FILE, {"triggers": [{
        "id": "w1", "user_id": "U1", "channel_id": "C9", "message_ts": "", "kind": "channel_emoji",
        "emoji": "ticket", "count": 0, "prompt": "open a ticket for it", "filter": {}, "hourly_cap": 5,
        "reply_in_thread": True, "seen_ts": [], "fired_at": [], "origin_channel": "C1", "origin_thread": "5.5",
        "link": "https://slack.com/app_redirect?channel=C9", "created_at": NOW, "expires_at": NOW + 86400}]})

    text = status_text("C1", "5.5", "U1")

    assert "• channel watch: in <#C9>, on a :ticket: reaction on any message: open a ticket for it" in text
    assert "that message" not in text
