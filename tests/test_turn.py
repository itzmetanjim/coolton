from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import listeners.events.turn as turn


@pytest.fixture(autouse=True)
def isolated_inflight_store(tmp_path, monkeypatch):
    import agent.inflight_runs as inflight_runs
    monkeypatch.setattr(inflight_runs, "STORE_PATH", tmp_path / "inflight_runs.json")


@pytest.fixture
def mocks(monkeypatch):
    client = Mock()
    say = Mock()
    say_stream = Mock()
    logger = Mock()

    monkeypatch.setattr(turn, "conversation_store", Mock())

    result = SimpleNamespace(
        output="Here is the answer.",
        all_messages=lambda: ["msg1"],
    )

    monkeypatch.setattr(turn, "run_agent", Mock(return_value=result))
    monkeypatch.setattr(turn, "AgentDeps", Mock(side_effect=lambda **kw: SimpleNamespace(
        client=kw["client"],
        user_id=kw["user_id"],
        channel_id=kw["channel_id"],
        thread_ts=kw["thread_ts"],
        message_ts=kw["message_ts"],
        user_token=kw["user_token"],
        provider_tag_filter=kw.get("provider_tag_filter"),
        debug_timer=kw.get("debug_timer"),
        plan_ts=None,
        plan_tasks={},
        should_skip=False,
        skip_preserve=False,
        halt_reason="",
        model_used="",
        run_started_at=kw.get("run_started_at", 0.0),
    )))

    import agent.plan_block as pb
    monkeypatch.setattr(pb, "send_plan_message", Mock(return_value="100.200"))
    monkeypatch.setattr(pb, "finalize_plan_message", Mock())
    monkeypatch.setattr(pb, "complete_plan_message", Mock())
    monkeypatch.setattr(pb, "delete_plan_message", Mock())
    monkeypatch.setattr(pb, "set_plan_error", Mock())

    import agent.kevinton as kev
    monkeypatch.setattr(kev, "spawn_kevinton", Mock())

    import agent.hcai_status as hcai_status
    hcai_warn = Mock()
    monkeypatch.setattr(hcai_status, "check_and_warn_async", hcai_warn)

    return SimpleNamespace(
        client=client, say=say, say_stream=say_stream, logger=logger, hcai_warn=hcai_warn,
    )


def _run_turn(mocks, text="hello"):
    return turn.run_agent_turn(
        client=mocks.client,
        say_stream=mocks.say_stream,
        say=mocks.say,
        logger=mocks.logger,
        channel_id="C1",
        thread_ts="1.1",
        message_ts="111.111",
        user_id="U1",
        user_token="xoxp-user",
        text=text,
        history=None,
    )


def test_banned_user_short_circuits_before_any_work(mocks, monkeypatch):
    import agent.ban_store as ban_store
    monkeypatch.setattr(ban_store, "is_banned", lambda user_id: user_id == "U1")

    _run_turn(mocks, text="hello")

    turn.run_agent.assert_not_called()
    mocks.client.api_call.assert_not_called()
    mocks.say.assert_called_once()
    assert "banned" in mocks.say.call_args.kwargs["text"]

    import agent.plan_block as pb
    pb.send_plan_message.assert_not_called()


def test_happy_path(mocks):
    import agent.plan_block as pb
    _run_turn(mocks)

    # The thread's agent session is `processing` for the turn and `active` after it.
    statuses = [c.kwargs["json"]["status"] for c in mocks.client.api_call.call_args_list
                if c.args[0] == "agents.sessions.setStatus"]
    assert statuses == ["processing", "active"]

    pb.send_plan_message.assert_called_once()
    pb.finalize_plan_message.assert_called_once()
    pb.complete_plan_message.assert_called_once()
    pb.delete_plan_message.assert_not_called()

    # streamed the model output
    streamer = mocks.say_stream.return_value
    streamer.append.assert_called_once_with(markdown_text="Here is the answer.")
    streamer.stop.assert_called_once()

    # history persisted
    turn.conversation_store.set_history.assert_called_once_with(
        "C1", "1.1", ["msg1"], last_seen_ts="111.111",
        started_from=turn.conversation_store.get_history.return_value)

    import agent.kevinton as kev
    kev.spawn_kevinton.assert_called_once()


def test_hcai_status_checked_on_a_slack_turn(mocks):
    """agent.hcai_status.check_and_warn_async runs whenever a Slack turn
    starts, so a low HCAI balance gets flagged into the thread it's about to
    degrade — see agent.hcai_status."""
    _run_turn(mocks)
    mocks.hcai_warn.assert_called_once()
    client, channel, thread, turn_started_at = mocks.hcai_warn.call_args.args
    assert (client, channel, thread) == (mocks.client, "C1", "1.1") and turn_started_at > 0


def test_a_web_turn_runs_on_the_web_platform(mocks):
    """Web turns used to run as Slack ones: Slack's prompt, a Slack channel "web"."""
    from agent.platforms.web import WebPlatform

    _run_turn(mocks)
    assert turn.AgentDeps.call_args.kwargs["platform"] is None  # Slack's, the default

    surface = Mock()
    surface.name = "web"
    turn.run_agent_turn(client=mocks.client, logger=mocks.logger, channel_id="web", thread_ts="convo-1",
                        message_ts="1.0", user_id="U1", user_token=None, text="hi", history=None, surface=surface)
    assert isinstance(turn.AgentDeps.call_args.kwargs["platform"], WebPlatform)


def test_skip_path_deletes_plan_and_does_not_stream(mocks):
    import agent.plan_block as pb

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = fake_run_agent
    _run_turn(mocks, text="skip this")

    pb.delete_plan_message.assert_called_once()
    pb.finalize_plan_message.assert_not_called()
    pb.complete_plan_message.assert_not_called()
    mocks.say_stream.assert_not_called()
    turn.conversation_store.set_history.assert_called_once()

    import agent.kevinton as kev
    kev.spawn_kevinton.assert_not_called()


def test_skip_preserve_path_keeps_plan_and_history_but_still_sends_nothing(mocks):
    """skip(preserve=True) — real work happened this turn (e.g. a background
    job started) before deciding not to send a final reply. Unlike plain
    skip(), the plan/thinking block and the turn's history must survive."""
    import agent.plan_block as pb

    halted = ["msg1", "msg2-tool-result"]

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        deps.skip_preserve = True
        return SimpleNamespace(output="", all_messages=lambda: halted)

    turn.run_agent.side_effect = fake_run_agent
    _run_turn(mocks, text="do the thing then skip")

    pb.delete_plan_message.assert_not_called()
    pb.complete_plan_message.assert_called_once()
    pb.finalize_plan_message.assert_not_called()
    pb.set_plan_error.assert_not_called()
    mocks.say_stream.assert_not_called()
    turn.conversation_store.set_history.assert_called_once_with(
        "C1", "1.1", halted, last_seen_ts="111.111",
        started_from=turn.conversation_store.get_history.return_value)

    import agent.kevinton as kev
    kev.spawn_kevinton.assert_not_called()


def test_stop_path_keeps_plan_and_sets_error(mocks):
    import agent.plan_block as pb

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        deps.halt_reason = "!stop requested"
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = fake_run_agent
    _run_turn(mocks, text="stop this")

    pb.delete_plan_message.assert_not_called()
    pb.set_plan_error.assert_called_once()
    args, kwargs = pb.set_plan_error.call_args
    assert "manually stopped" in args[1]
    pb.finalize_plan_message.assert_not_called()
    pb.complete_plan_message.assert_not_called()
    mocks.say_stream.assert_not_called()

    import agent.kevinton as kev
    kev.spawn_kevinton.assert_not_called()


def test_error_path_reports_and_sets_plan_error(mocks):
    import agent.plan_block as pb

    turn.run_agent.side_effect = RuntimeError("boom")
    with patch("agent.admin_alerts.notify_admin") as notify:
        _run_turn(mocks)

    pb.set_plan_error.assert_called_once()
    say_text = mocks.say.call_args.kwargs["text"]
    # People get one plain line; the raw error goes to the admin.
    assert "RuntimeError" in say_text and "boom" not in say_text
    assert "boom" in notify.call_args.args[0]
    assert mocks.say.call_args.kwargs["thread_ts"] == "1.1"


def test_status_api_failure_does_not_block_the_turn(mocks):
    """The agent session status (agent.thread_status) is cosmetic: a flaky or erroring
    status API must not prevent the actual turn from running."""
    import agent.plan_block as pb

    mocks.client.api_call.side_effect = Exception("status api down")
    _run_turn(mocks)

    mocks.say.assert_not_called()
    pb.complete_plan_message.assert_called_once()


def test_streaming_failure_falls_back_to_chat_post_message(mocks):
    import agent.plan_block as pb

    mocks.say_stream.return_value.append.side_effect = Exception(
        "SlackApiError: msg_too_long"
    )
    _run_turn(mocks)

    # no "something went wrong" warning; the response was delivered instead
    mocks.say.assert_not_called()
    pb.complete_plan_message.assert_called_once()

    posts = mocks.client.chat_postMessage.call_args_list
    assert posts
    texts = [c.kwargs["markdown_text"] for c in posts if "markdown_text" in c.kwargs]
    assert texts == ["Here is the answer."]
    assert any("blocks" in c.kwargs for c in posts)


def test_streaming_stop_failure_falls_back_to_chat_post_message(mocks):
    import agent.plan_block as pb

    mocks.say_stream.return_value.stop.side_effect = Exception("stream down")
    _run_turn(mocks)

    mocks.say.assert_not_called()
    pb.complete_plan_message.assert_called_once()
    texts = [c.kwargs["markdown_text"] for c in mocks.client.chat_postMessage.call_args_list if "markdown_text" in c.kwargs]
    assert texts == ["Here is the answer."]


def _run_channel_level_turn(mocks):
    turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say,
        logger=mocks.logger, channel_id="C1", thread_ts="", message_ts="111.111",
        user_id="U1", user_token="xoxp-user", text="hello", history=None,
    )


def test_channel_level_reply_streams_at_the_top_level(mocks):
    """thread_ts="" is a code channel's channel-level conversation (see
    agent.code_channel_store): Bolt's say_stream needs a thread, so the reply is
    streamed at the top level directly, with the feedback buttons."""
    import agent.plan_block as pb

    mocks.client.conversations_info.return_value = {"channel": {"context_team_id": "T1"}}
    mocks.client.api_call.return_value = Mock(data={"ok": True, "ts": "222.2"})
    _run_channel_level_turn(mocks)

    mocks.say_stream.assert_not_called()
    pb.complete_plan_message.assert_called_once()
    (start, start_kw), (stop, stop_kw) = [(c.args[0], c.kwargs["json"]) for c in mocks.client.api_call.call_args_list
                                          if c.args[0].startswith("chat.")]
    assert (start, stop) == ("chat.startStream", "chat.stopStream")
    assert "thread_ts" not in start_kw and start_kw["markdown_text"] == "Here is the answer."
    assert start_kw["recipient_team_id"] == "T1" and stop_kw["ts"] == "222.2" and stop_kw["blocks"]


def test_channel_level_reply_is_posted_when_it_cant_stream(mocks):
    import agent.plan_block as pb

    mocks.client.api_call.side_effect = Exception("stream refused")
    _run_channel_level_turn(mocks)

    mocks.say_stream.assert_not_called()
    pb.complete_plan_message.assert_called_once()
    posts = mocks.client.chat_postMessage.call_args_list
    texts = [c.kwargs["markdown_text"] for c in posts if "markdown_text" in c.kwargs]
    assert texts == ["Here is the answer."]
    assert all(c.kwargs.get("thread_ts") is None for c in posts)


def test_a_reply_too_long_for_one_message_is_posted_in_parts_without_streaming(mocks):
    """Slack rejects a markdown_text over 12,000 chars (msg_too_long), streamed or not."""
    from agent.message_split import MARKDOWN_LIMIT

    long_reply = "\n\n".join(f"paragraph {i} " + "word " * 200 for i in range(30))
    turn.run_agent.return_value.output = long_reply
    _run_turn(mocks)

    mocks.say_stream.assert_not_called()
    parts = [c.kwargs["markdown_text"] for c in mocks.client.chat_postMessage.call_args_list if "markdown_text" in c.kwargs]
    assert len(parts) > 1 and all(len(p) <= MARKDOWN_LIMIT for p in parts)
    assert parts[0].startswith("paragraph 0") and "paragraph 29" in parts[-1]


# ---------------------------------------------------------------------------
# [!WITH:tag] provider tag directive
# ---------------------------------------------------------------------------


@pytest.fixture
def a_known_tag(isolated_config):
    """[!WITH:tag] validity comes from provider_config.get_all_tags(), which
    reads the real providers.json — isolate it here so these tests exercise
    extract_tag_directive's own logic (known vs. unknown tag) rather than
    depending on "luna" specifically still being a real configured tag."""
    isolated_config({
        "providers": [{"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"}],
        "models": [{"provider": "p1", "model": "m1", "tags": ["luna"], "context_window": 100_000}],
    })


def test_valid_tag_directive_is_stripped_and_forces_provider(mocks, a_known_tag):
    _run_turn(mocks, text="hi [!WITH:luna] there")

    call_text = turn.run_agent.call_args.args[0]
    assert "[!WITH:" not in call_text
    assert "hi" in call_text and "there" in call_text

    deps_used = turn.run_agent.call_args.args[1]
    assert deps_used.provider_tag_filter == "luna"

    # a live directive is not an error — the turn proceeds normally
    turn.conversation_store.set_history.assert_called_once()


def test_invalid_tag_directive_short_circuits_before_any_work(mocks, a_known_tag):
    _run_turn(mocks, text="hi [!WITH:bogus] there")

    turn.run_agent.assert_not_called()
    mocks.client.api_call.assert_not_called()
    mocks.say.assert_called_once()
    error_text = mocks.say.call_args.kwargs["text"]
    assert "bogus" in error_text
    assert "luna" in error_text

    import agent.plan_block as pb
    pb.send_plan_message.assert_not_called()
    turn.conversation_store.set_history.assert_not_called()


def test_escaped_tag_directive_is_left_literal_with_backslash_stripped(mocks, a_known_tag):
    _run_turn(mocks, text=r"hi \[!WITH:luna] there")

    call_text = turn.run_agent.call_args.args[0]
    assert call_text == "hi [!WITH:luna] there"

    deps_used = turn.run_agent.call_args.args[1]
    assert deps_used.provider_tag_filter is None


def test_no_tag_directive_leaves_provider_tag_filter_none(mocks):
    _run_turn(mocks, text="just a normal message")

    deps_used = turn.run_agent.call_args.args[1]
    assert deps_used.provider_tag_filter is None


def test_thread_is_marked_active_during_run_and_inactive_after(mocks):
    from agent.active_runs import is_run_active

    seen_active_mid_run = {}

    def fake_run_agent(text, deps, **kwargs):
        seen_active_mid_run["value"] = is_run_active("C1", "1.1")
        return SimpleNamespace(output="Here is the answer.", all_messages=lambda: ["msg1"])

    turn.run_agent.side_effect = fake_run_agent

    _run_turn(mocks)

    assert seen_active_mid_run["value"] is True
    assert is_run_active("C1", "1.1") is False


def test_thread_marked_inactive_even_when_run_raises(mocks):
    from agent.active_runs import is_run_active

    turn.run_agent.side_effect = RuntimeError("boom")

    _run_turn(mocks)

    assert is_run_active("C1", "1.1") is False


def test_steering_queue_cleared_when_run_finishes(mocks):
    from agent.steering_store import clear_steering_messages, peek_steering_messages, queue_steering_message

    queue_steering_message("C1", "1.1", "leftover", "U9")
    try:
        _run_turn(mocks)
        assert peek_steering_messages("C1", "1.1") == []
    finally:
        clear_steering_messages("C1", "1.1")


def test_stranded_steering_message_gets_a_fresh_turn(mocks):
    """A message can land in the steering queue for a run that's about to end without
    ever getting folded into a live tool result — most commonly the !stop race
    (stop_requested_for is only checked at the next before_tool_execute call, so a
    message sent right after !stop can still be queued for the dying run). The old
    behavior silently discarded it here, so the thread just stopped answering
    anything. It must now get a real, fresh turn instead."""
    from agent.steering_store import clear_steering_messages, queue_steering_message

    queue_steering_message("C1", "1.1", "are you still there?", "U2", "222.222")
    try:
        _run_turn(mocks)
    finally:
        clear_steering_messages("C1", "1.1")

    assert turn.run_agent.call_count == 2
    second_call = turn.run_agent.call_args_list[1]
    assert second_call.args[0] == "are you still there?"
    second_deps = second_call.args[1]
    assert second_deps.user_id == "U2"
    assert second_deps.message_ts == "222.222"


def test_each_stranded_sender_gets_their_own_turn_in_order(mocks):
    """Only the requester's messages fold into a running turn, so several people's can
    be left over: every one is answered, one turn per sender, in order."""
    from agent.steering_store import clear_steering_messages, queue_steering_message

    queue_steering_message("C1", "1.1", "first from U2", "U2", "1.2")
    queue_steering_message("C1", "1.1", "more from U2", "U2", "1.3")
    queue_steering_message("C1", "1.1", "from U3", "U3", "1.4")
    try:
        _run_turn(mocks)
    finally:
        clear_steering_messages("C1", "1.1")

    later = [(c.args[0], c.args[1].user_id) for c in turn.run_agent.call_args_list[1:]]
    assert later == [("first from U2\n\nmore from U2", "U2"), ("from U3", "U3")]


def test_a_stranded_note_about_someones_background_work_runs_as_a_wake_up_for_them(mocks):
    """A finished job or subagent held back from someone else's turn (agent.turn_guard)
    gets the turn it would have had: automated, on behalf of its owner, and steered by
    anyone whose words it quotes."""
    from agent.steering_store import clear_steering_messages, queue_steering_message

    queue_steering_message("C1", "1.1", "[SYSTEM: your job finished]", "", owner="U0OWNER1", steered_by="U0OTHER1")
    try:
        _run_turn(mocks)
    finally:
        clear_steering_messages("C1", "1.1")

    second = turn.AgentDeps.call_args_list[1].kwargs
    assert (second["user_id"], second["on_behalf_of"]) == ("AUTOMATED", "U0OWNER1")
    from agent.turn_guard import guard_of
    assert guard_of(turn.run_agent.call_args_list[1].args[1]).steered_by_other == "U0OTHER1"


def test_a_turn_steered_from_the_start_has_no_admin_rights(mocks, monkeypatch):
    """A channel watch's turn carries the matched message's author's words: it must act as
    a non-admin even for an admin owner, the way a folded-in message from them would."""
    from agent import admin_alerts
    from agent.turn_guard import admin_rights

    monkeypatch.setattr(admin_alerts, "ADMIN_USER_IDS", ("U0ADMIN01",))
    turn.run_agent_turn(client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
                        channel_id="C1", thread_ts="1.1", message_ts="111.111", user_id="AUTOMATED",
                        user_token=None, text="[SYSTEM: the watch fired]", history=None,
                        on_behalf_of="U0ADMIN01", steered_by="U0OTHER1")
    deps = turn.run_agent.call_args.args[1]
    assert admin_rights(deps, "U0ADMIN01")() is False


def test_stopped_run_context_preserved_for_stranded_steering_message(mocks, monkeypatch):
    """!stop halts a run that already made real tool-call progress (deps.halted_messages).
    A message answered via the stranded-steering recovery must still see that progress
    as history — not restart from a blank slate, losing everything the stopped run
    already did."""
    from agent.steering_store import clear_steering_messages, queue_steering_message

    halted_messages = ["partial-progress-from-the-stopped-run"]
    calls = {"n": 0}

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        calls["n"] += 1
        if calls["n"] == 1:
            deps.should_skip = True
            deps.halt_reason = "!stop requested"
            queue_steering_message("C1", "1.1", "try again", "U1", "333.333")

        class _Result:
            output = ""

            def all_messages(self):
                return halted_messages

        return _Result()

    turn.run_agent.side_effect = fake_run_agent

    store = {}
    monkeypatch.setattr(turn.conversation_store, "set_history", lambda ch, th, msgs, **kw: store.__setitem__((ch, th), msgs))
    monkeypatch.setattr(turn.conversation_store, "get_history", lambda ch, th: store.get((ch, th)))

    try:
        _run_turn(mocks)
    finally:
        clear_steering_messages("C1", "1.1")

    assert turn.run_agent.call_count == 2
    second_call = turn.run_agent.call_args_list[1]
    assert second_call.kwargs["message_history"] == halted_messages


def test_stranded_steering_recursion_stops_at_the_depth_limit(mocks, monkeypatch):
    """Each stranded-steering recovery is a real recursive call (a new stack
    frame), not a loop. If something keeps re-stranding a message on every
    single turn (a bug elsewhere, or just enough near-simultaneous messages),
    it must not grow the stack without bound — it should give up after
    _MAX_STRANDED_RECURSION_DEPTH turns rather than recursing forever."""
    from agent.steering_store import clear_steering_messages, queue_steering_message

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        # Every single turn strands another message for the next one to pick up.
        queue_steering_message("C1", "1.1", "again", "U1", "999.999")

        class _Result:
            output = "ok"

            def all_messages(self):
                return []

        return _Result()

    turn.run_agent.side_effect = fake_run_agent

    try:
        _run_turn(mocks)
    finally:
        clear_steering_messages("C1", "1.1")

    # The very first call, plus one recursive call per depth level allowed —
    # never unbounded.
    assert turn.run_agent.call_count == turn._MAX_STRANDED_RECURSION_DEPTH + 1
    mocks.logger.error.assert_called_once()


# ---------------------------------------------------------------------------
# agent.inflight_runs wiring — a turn that completes (success or error)
# clears its own record; only one killed mid-flight (no finally block ever
# ran) should be left for resume_orphaned_runs to find at the next startup.
# ---------------------------------------------------------------------------


def test_inflight_run_is_recorded_then_cleared_on_success(mocks):
    from agent.inflight_runs import pop_all

    _run_turn(mocks, text="hello")

    assert pop_all() == []


def test_inflight_run_is_recorded_with_the_original_pre_mutation_text(mocks, a_known_tag):
    """Recorded *before* extract_tag_directive strips the [!WITH:tag] prefix —
    a resumed turn should see exactly what the user originally sent."""
    import agent.inflight_runs as inflight_runs

    captured = {}
    orig_record_start = inflight_runs.record_start

    def spy_record_start(*args, **kwargs):
        captured.update(kwargs)
        return orig_record_start(*args, **kwargs)

    turn.run_agent.side_effect = lambda text, deps, **kw: SimpleNamespace(
        output="ok", all_messages=lambda: [],
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(inflight_runs, "record_start", spy_record_start)
        raw_text = f"[!WITH:{a_known_tag}] hello"
        _run_turn(mocks, text=raw_text)

    assert captured["text"] == raw_text
    assert captured["is_slack"] is True


def test_inflight_run_is_cleared_even_when_run_raises(mocks):
    from agent.inflight_runs import pop_all

    turn.run_agent.side_effect = RuntimeError("boom")
    _run_turn(mocks)

    assert pop_all() == []


def test_inflight_run_left_behind_if_never_reaches_finally(mocks):
    """Simulates the actual restart scenario: the process dies mid-turn, so
    run_agent_turn's `finally` (where record_finished lives) never runs at
    all. Bypasses _run_turn's normal call so nothing clears the record."""
    from agent.inflight_runs import pop_all, record_start

    record_start("C1", "1.1", message_ts="111.111", user_id="U1", text="hello", is_slack=True)

    entries = pop_all()
    assert len(entries) == 1
    assert entries[0] == {
        "channel_id": "C1", "thread_ts": "1.1", "message_ts": "111.111",
        "user_id": "U1", "text": "hello", "is_slack": True, "on_behalf_of": "",
    }


# ---------------------------------------------------------------------------
# resume_orphaned_runs — re-runs whatever agent.inflight_runs.pop_all()
# reports as orphaned by a restart/crash, one per background thread.
# ---------------------------------------------------------------------------


def test_resume_orphaned_runs_reruns_a_slack_turn(monkeypatch):
    from agent.inflight_runs import record_start
    from thread_context import conversation_store

    record_start("C1", "1.1", message_ts="111.111", user_id="AUTOMATED", text="hello", is_slack=True,
                 on_behalf_of="U1")

    client = Mock()
    logger = Mock()
    calls = []
    monkeypatch.setattr(turn, "run_agent_turn", lambda **kw: calls.append(kw))
    monkeypatch.setattr(conversation_store, "get_history", lambda c, t: ["history"])

    result = turn.resume_orphaned_runs(client, logger)

    # Give the spawned background thread a moment to run.
    import time
    for _ in range(50):
        if calls:
            break
        time.sleep(0.01)

    assert result == set()
    assert len(calls) == 1
    assert calls[0]["channel_id"] == "C1"
    assert calls[0]["thread_ts"] == "1.1"
    assert calls[0]["message_ts"] == "111.111"
    assert calls[0]["user_id"] == "AUTOMATED"
    assert calls[0]["on_behalf_of"] == "U1"  # still credits who the automated turn acts for
    assert calls[0]["text"] == "hello"
    assert calls[0]["history"] == ["history"]
    client.chat_postMessage.assert_called_once()
    assert "restart" in client.chat_postMessage.call_args.kwargs["text"]


def test_a_quiet_scheduled_run_cut_off_by_a_restart_resumes_quiet(mocks, monkeypatch):
    """A quiet scheduled run killed mid-turn comes back quiet, as its task's run and with no
    usage tip: no restart notice, no plan block, nothing under a reply it never had."""
    import time

    from agent import inflight_runs
    from thread_context import conversation_store

    # The record the run leaves while it's going (the process dies before its finally).
    seen = {}

    def die_mid_turn(text, deps, **kw):
        seen.update(inflight_runs.current("C1", "1.1"))
        return SimpleNamespace(output="ok", all_messages=lambda: [])

    turn.run_agent.side_effect = die_mid_turn
    turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="1.1", user_id="U1", user_token=None,
        text="check the deploy", history=None, quiet=True, scheduled_task_id="task1",
    )
    inflight_runs.record_start(seen.pop("channel_id"), seen.pop("thread_ts"), **seen)

    client = Mock()
    calls = []
    monkeypatch.setattr(turn, "run_agent_turn", lambda **kw: calls.append(kw))
    monkeypatch.setattr(conversation_store, "get_history", lambda c, t: [])
    turn.resume_orphaned_runs(client, Mock())
    for _ in range(50):
        if calls:
            break
        time.sleep(0.01)

    assert len(calls) == 1
    assert calls[0]["quiet"] is True and calls[0]["scheduled_task_id"] == "task1"
    client.chat_postMessage.assert_not_called()


def test_a_turn_without_a_tip_resumes_without_one(monkeypatch):
    """A code channel's activation turn (tips=False) cut off by a restart gets no tip either."""
    import time

    from agent.inflight_runs import record_start
    from thread_context import conversation_store

    record_start("C1", "", message_ts="1.1", user_id="U1", text="set up", is_slack=True, tips=False)
    record_start("C2", "2.2", message_ts="2.2", user_id="U2", text="hi", is_slack=True)
    calls = []
    monkeypatch.setattr(turn, "run_agent_turn", lambda **kw: calls.append(kw))
    monkeypatch.setattr(conversation_store, "get_history", lambda c, t: [])
    turn.resume_orphaned_runs(Mock(), Mock())
    for _ in range(50):
        if len(calls) == 2:
            break
        time.sleep(0.01)

    tips = {c["channel_id"]: c["tips"] for c in calls}
    assert tips == {"C1": False, "C2": True}
    assert all(c["quiet"] is False and c["scheduled_task_id"] == "" for c in calls)


def test_resume_orphaned_runs_reruns_a_web_turn(monkeypatch):
    import time

    from agent.inflight_runs import record_start

    record_start("web", "conv1", message_ts="5", user_id="U1", text="hello", is_slack=False, on_behalf_of="U2")

    import web.runner as runner
    calls = []
    monkeypatch.setattr(runner, "resume_turn", lambda *a, **k: calls.append((a, k["on_behalf_of"])))

    result = turn.resume_orphaned_runs(Mock(), Mock())

    for _ in range(50):
        if calls:
            break
        time.sleep(0.01)

    assert result == {"conv1"}
    assert calls == [(("conv1", "U1", "hello", 5), "U2")]


def test_resume_orphaned_runs_skips_a_web_entry_with_a_bad_message_ts():
    from agent.inflight_runs import pop_all, record_start

    record_start("web", "conv1", message_ts="not-a-number", user_id="U1", text="hello", is_slack=False)

    result = turn.resume_orphaned_runs(Mock(), Mock())

    assert result == set()
    assert pop_all() == []


# ---------------------------------------------------------------------------
# [!DEBUG] timing report
# ---------------------------------------------------------------------------


def _posted_texts(mocks):
    return [c.kwargs.get("markdown_text") or c.kwargs.get("text") or "" for c in mocks.client.chat_postMessage.call_args_list]


def test_debug_directive_is_stripped_and_posts_a_timing_report_after_the_reply(mocks):
    _run_turn(mocks, text="hi [!DEBUG] there")

    call_text = turn.run_agent.call_args.args[0]
    assert "[!DEBUG]" not in call_text and "hi" in call_text and "there" in call_text
    assert turn.run_agent.call_args.args[1].debug_timer is not None

    reports = [t for t in _posted_texts(mocks) if "[!DEBUG] timing" in t]
    assert len(reports) == 1
    for phase in ("setup (before the model started)", "agent run", "posting the reply", "saving history"):
        assert phase in reports[0]
    # posted in the same thread, after the reply was streamed
    report_call = next(c for c in mocks.client.chat_postMessage.call_args_list if "[!DEBUG] timing" in (c.kwargs.get("markdown_text") or ""))
    assert report_call.kwargs["thread_ts"] == "1.1"
    mocks.say_stream.return_value.stop.assert_called_once()


def test_no_debug_directive_means_no_timer_and_no_report(mocks):
    _run_turn(mocks, text="hi there")
    assert turn.run_agent.call_args.args[1].debug_timer is None
    assert not any("[!DEBUG] timing" in t for t in _posted_texts(mocks))


def test_debug_report_is_still_posted_when_the_run_fails(mocks):
    turn.run_agent.side_effect = RuntimeError("boom")
    _run_turn(mocks, text="[!DEBUG] hi")
    assert any("[!DEBUG] timing" in t for t in _posted_texts(mocks))


# ---------------------------------------------------------------------------
# Footer line under the reply: how long it took, or that a background job
# is still going.
# ---------------------------------------------------------------------------


def _footer_text(mocks):
    blocks = mocks.say_stream.return_value.stop.call_args.kwargs["blocks"]
    return blocks[0].to_dict()["elements"][0]["text"].split(" · ")[0]  # the usage tip follows " · "


def test_reply_footer_says_how_long_the_turn_took(mocks, monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda ch, th: False)
    _run_turn(mocks)
    footer = _footer_text(mocks)
    assert footer.startswith("_done in ") and footer.endswith("s_")


def test_reply_footer_says_background_work_is_still_running(mocks, monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda ch, th: (ch, th) == ("C1", "1.1"))
    _run_turn(mocks)
    assert _footer_text(mocks) == "_working in the background, I'll post here when it's done_"


def test_turn_footer_formats_long_turns_in_minutes(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda ch, th: False)
    monkeypatch.setattr(turn.time, "perf_counter", lambda: 1000.0 + 133.4)
    assert turn._turn_footer("C1", "1.1", 1000.0) == "_done in 2m 13s_"


@pytest.mark.parametrize("message_ts,plan_ts,expect_status", [
    ("1.1", "100.200", True),    # new thread: after the plan message is posted
    ("1.1", None, False),        # new thread, plan message failed: never on an empty thread
    ("111.111", None, True),     # a reply: the thread already has messages
])
def test_session_status_waits_until_the_thread_has_a_reply(mocks, message_ts, plan_ts, expect_status):
    """Slack's stop button on a thread that's only its root message is easy to hit by accident."""
    import agent.plan_block as pb

    pb.send_plan_message.return_value = plan_ts
    order = []
    pb.send_plan_message.side_effect = lambda deps: order.append("plan") or plan_ts
    mocks.client.api_call.side_effect = lambda method, **kw: order.append(method)

    turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts=message_ts, user_id="U1", user_token="xoxp-user",
        text="hello", history=None,
    )

    statuses = [m for m in order if m == "agents.sessions.setStatus"]
    assert bool(statuses) == expect_status
    if expect_status:
        assert order.index("plan") < order.index("agents.sessions.setStatus")


def test_a_reply_cut_off_by_the_output_limit_says_so():
    cut = SimpleNamespace(response=SimpleNamespace(finish_reason="length"))
    whole = SimpleNamespace(response=SimpleNamespace(finish_reason="stop"))
    assert "cut off" in turn.cut_off_note(cut)
    assert turn.cut_off_note(whole) == ""
    assert turn.cut_off_note(SimpleNamespace()) == ""


def test_a_stop_while_the_reply_was_being_written_drops_the_reply(mocks, monkeypatch):
    """!stop sent after the model's last step used to be ignored: the reply was posted anyway."""
    import agent.plan_block as pb
    from agent import stop_store

    def fake_run_agent(text, deps, **kwargs):
        stop_store.request_stop("C1", "1.1")
        return SimpleNamespace(output="the answer", all_messages=lambda: ["request"])

    turn.run_agent.side_effect = fake_run_agent
    _run_turn(mocks)

    pb.set_plan_error.assert_called_once()
    assert "manually stopped" in pb.set_plan_error.call_args.args[1]
    pb.finalize_plan_message.assert_not_called()
    mocks.say_stream.assert_not_called()
    turn.conversation_store.set_history.assert_called_once()
    assert turn.conversation_store.set_history.call_args.args[2] == ["request"]


def test_an_answered_message_is_remembered_but_a_skipped_one_is_not(mocks):
    """An edit to a message coolton answered offers a re-answer (listeners.events.edits);
    one it chose not to answer has nothing to re-answer."""
    from agent import answered_messages

    answered_messages.clear()
    _run_turn(mocks)
    assert answered_messages.recent("C1", "111.111")["user_id"] == "U1"

    answered_messages.clear()

    def skipping(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = skipping
    _run_turn(mocks)
    assert answered_messages.recent("C1", "111.111") is None


def _run_quiet_turn(mocks):
    return turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="1.1", user_id="U1", user_token=None,
        text="[SYSTEM: scheduled task t1 fired.]\ncheck", history=None, quiet=True, scheduled_task_id="t1",
    )


def test_a_quiet_scheduled_run_that_skips_leaves_nothing_in_the_thread(mocks):
    import agent.plan_block as pb

    def fake_run_agent(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        deps.halt_reason = "skip"
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = fake_run_agent
    outcome = _run_quiet_turn(mocks)

    assert outcome == "skipped"
    pb.send_plan_message.assert_not_called()
    mocks.say_stream.assert_not_called()
    mocks.say.assert_not_called()
    statuses = [c.kwargs["json"]["status"] for c in mocks.client.api_call.call_args_list
                if c.args[0] == "agents.sessions.setStatus"]
    assert "processing" not in statuses
    kwargs = turn.AgentDeps.call_args.kwargs
    assert kwargs["quiet"] is True and kwargs["scheduled_task_id"] == "t1"


def test_a_quiet_scheduled_run_with_a_report_posts_only_the_reply(mocks):
    import agent.plan_block as pb

    outcome = _run_quiet_turn(mocks)

    assert outcome == "ok"
    pb.send_plan_message.assert_not_called()
    mocks.say_stream.return_value.append.assert_called_once_with(markdown_text="Here is the answer.")


def test_run_agent_turn_reports_how_it_ended(mocks):
    assert _run_turn_outcome(mocks) == "ok"

    def stopped(text, deps, message_history=None, images=None, resume_from=None):
        deps.should_skip = True
        deps.halt_reason = "!stop requested"
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = stopped
    assert _run_turn_outcome(mocks) == "stopped"

    turn.run_agent.side_effect = RuntimeError("boom")
    with patch("agent.admin_alerts.notify_admin"):
        outcome = _run_turn_outcome(mocks)
    assert outcome.startswith("error:") and "boom" not in outcome


def _run_turn_outcome(mocks):
    return turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="111.111", user_id="U1", user_token=None,
        text="hello", history=None,
    )


def test_a_turn_says_how_it_ended(mocks):
    """agent.scheduler counts a scheduled task's failures from this."""
    assert _run_turn(mocks) == "ok"

    def skip(text, deps, **kw):
        deps.should_skip = True
        return SimpleNamespace(output="", all_messages=lambda: [])

    turn.run_agent.side_effect = skip
    assert _run_turn(mocks) == "skipped"

    turn.run_agent.side_effect = RuntimeError("boom")
    with patch("agent.admin_alerts.notify_admin"):
        outcome = _run_turn(mocks)
    assert outcome.startswith("error:") and outcome.removeprefix("error:") == mocks.say.call_args.kwargs["text"]


def test_a_turn_refused_for_budget_is_not_an_error(mocks):
    from agent.usage_budget import OverBudget

    turn.run_agent.side_effect = OverBudget("you've used today's coolton budget")
    assert _run_turn(mocks) == "over_budget"


def test_a_bad_directive_is_an_error_a_scheduled_task_can_count(mocks, a_known_tag):
    """A scheduled task's prompt is the same every run, so a bad [!WITH:tag] in it
    fails every run: it has to count toward the task's auto-pause."""
    outcome = _run_turn(mocks, text="hi [!WITH:bogus] there")
    assert outcome == f"error:{mocks.say.call_args.kwargs['text']}"


def test_no_model_answering_is_an_outage_not_an_error(mocks):
    from agent.turn_errors import ALL_FAILED

    turn.run_agent.side_effect = RuntimeError(f"{ALL_FAILED}: p1 timed out; p2 503")
    with patch("agent.admin_alerts.notify_admin"):
        assert _run_turn(mocks) == "unavailable"
    assert "couldn't reach any of its AI models" in mocks.say.call_args.kwargs["text"]


def test_a_maintenance_run_acts_with_none_of_the_maintainers_admin_powers(mocks, monkeypatch):
    """The run reads feedback and logs anyone could have written: its prompt reaches the
    model, but with no admin rights, skill changes going to review, and no kevinton (whose
    input would be the run's private trace)."""
    import time

    import agent.kevinton as kev
    from agent import maintenance, skill_review
    from agent.turn_guard import admin_rights

    monkeypatch.delenv("AUTO_ACCEPT_SKILLS", raising=False)

    def run(**extra):
        turn.run_agent.reset_mock()
        kev.spawn_kevinton.reset_mock()
        turn.run_agent_turn(
            client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
            channel_id="D0MAINT001", thread_ts="5.5", message_ts="5.5", user_id="UADMIN1",
            user_token="xoxp-user", text=maintenance.prompt(time.time() - 7 * 86400), history=None, tips=False,
            **extra,
        )
        turn.run_agent.assert_called_once()
        return turn.run_agent.call_args.args[1]

    deps = run()  # the same admin, asking in an ordinary turn
    assert admin_rights(deps, "UADMIN1")() and not skill_review.needs_review(deps)
    kev.spawn_kevinton.assert_called_once()

    deps = run(maintenance=True)
    assert not admin_rights(deps, "UADMIN1")()
    assert skill_review.needs_review(deps)
    kev.spawn_kevinton.assert_not_called()

def test_a_transcript_saved_while_the_turn_sets_up_is_kept(mocks, monkeypatch, tmp_path):
    """The snapshot the end-of-turn save merges against is taken before setup's Slack
    calls, so a huddle transcript saved while the plan block posts survives the turn."""
    from datetime import datetime, timezone

    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    import agent.plan_block as pb
    from thread_context.store import ConversationStore

    def req(text):
        return ModelRequest(parts=[UserPromptPart(content=text, timestamp=datetime.now(timezone.utc))])

    store = ConversationStore(directory=str(tmp_path / "conversations"), legacy_file=str(tmp_path / "c.json"))
    monkeypatch.setattr(turn, "conversation_store", store)
    store.set_history("C1", "1.1", [req("hi"), ModelResponse(parts=[TextPart("hey")])])
    history = store.get_history("C1", "1.1")

    def post_plan(deps):  # the huddle's 30-second save lands while the plan block posts
        store.set_history("C1", "1.1", [*history, req("[Transcript ...]")])
        return "100.200"

    monkeypatch.setattr(pb, "send_plan_message", Mock(side_effect=post_plan))
    turn.run_agent.return_value = SimpleNamespace(
        output="Here is the answer.", all_messages=lambda: [*history, req("q"), ModelResponse(parts=[TextPart("a")])])
    turn.run_agent_turn(client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
                        channel_id="C1", thread_ts="1.1", message_ts="111.111", user_id="U1",
                        user_token="xoxp-user", text="hello", history=history)

    texts = [p.content for m in store.get_history("C1", "1.1") for p in m.parts]
    assert texts == ["hi", "hey", "q", "a", "[Transcript ...]"]
