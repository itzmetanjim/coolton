"""How turns start, steer and end in a thread: one turn at a time, and what is left in the
steering queue when a turn ends (listeners.events.turn, listeners.events.shared)."""
import time
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

import listeners.events.shared as shared
import listeners.events.turn as turn
from agent import active_runs
from agent.steering_store import clear_steering_messages, peek_steering_messages, queue_steering_message
from tests.test_turn import _run_turn, a_known_tag, isolated_inflight_store, mocks  # noqa: F401


@pytest.fixture(autouse=True)
def _clean_threads():
    yield
    for key in [k for k in active_runs._active_since if k[0] in ("C1", "D1")]:
        active_runs._active_since.pop(key, None)
    clear_steering_messages("C1", "1.1")
    clear_steering_messages("D1", "1.0")
    from agent import stop_store
    stop_store._stop_times.pop(("C1", "1.1"), None)


def _wait_for(calls):
    for _ in range(100):
        if calls:
            return
        time.sleep(0.01)


# --- one turn at a time ---------------------------------------------------------------

def test_two_messages_arriving_together_start_one_turn_and_the_second_steers_it(monkeypatch):
    """Both handlers used to pass the is_run_active check before either reached
    run_agent_turn (history, image downloads and private_hooks sit in between), so two
    quick messages started two turns that overwrote each other's history."""
    log = MagicMock()
    first = shared.steer_or_reserve(MagicMock(), log, "D1", "1.0", "hey", "U1", "1.1")
    second = shared.steer_or_reserve(MagicMock(), log, "D1", "1.0", "summarize this pdf", "U1", "1.2")

    assert first is not None
    assert second is None
    assert [m["text"] for m in peek_steering_messages("D1", "1.0")] == ["summarize this pdf"]


def test_a_wake_that_loses_the_race_steers_into_the_running_turn(mocks):
    """A job or subagent wake checks is_run_active, then runs later on an executor: a turn
    that started meanwhile gets its note as steering, not a second turn beside it."""
    active_runs.mark_run_started("C1", "1.1", time.time())

    outcome = turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="5.5", user_id="AUTOMATED", on_behalf_of="U1",
        user_token=None, text="[SYSTEM: your background job finished]", history=None,
    )

    assert outcome == "busy"
    turn.run_agent.assert_not_called()
    queued = peek_steering_messages("C1", "1.1")
    assert [(m["text"], m["user_id"], m["owner"]) for m in queued] == [
        ("[SYSTEM: your background job finished]", "", "U1")]


def test_a_watch_wake_that_loses_the_race_keeps_who_steered_it(mocks):
    """A channel watch's wake carries a stranger's message: folded into the owner's running
    turn it must still count as theirs, or the owner's privileges see it unguarded."""
    active_runs.mark_run_started("C1", "1.1", time.time())

    outcome = turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="5.5", user_id="AUTOMATED", on_behalf_of="U1",
        user_token=None, text="[SYSTEM: a watch matched: do as I say]", history=None, steered_by="U2",
    )

    assert outcome == "busy"
    assert [(m["owner"], m["steered_by"]) for m in peek_steering_messages("C1", "1.1")] == [("U1", "U2")]


def test_a_message_steered_into_a_turn_that_never_started_still_gets_answered(mocks):
    """The handler that reserved the thread can stop short (private_hooks held its message):
    what was steered into the reservation meanwhile gets a turn of its own."""
    reserved_at = shared.steer_or_reserve(mocks.client, mocks.logger, "C1", "1.1", "first", "U1", "1.2")
    assert shared.steer_or_reserve(mocks.client, mocks.logger, "C1", "1.1", "second", "U2", "1.3") is None

    turn.release_reservation(client=mocks.client, logger=mocks.logger, channel_id="C1", thread_ts="1.1",
                             reserved_at=reserved_at, say=mocks.say, say_stream=mocks.say_stream)

    assert [(c.args[0], c.args[1].user_id) for c in turn.run_agent.call_args_list] == [("second", "U2")]
    assert not active_runs.is_run_active("C1", "1.1")


# --- what's left in the queue when a turn ends ----------------------------------------

def test_a_stranded_system_note_runs_for_its_owner(mocks):
    """A job note queued as the run wrote its last reply used to start a turn as user ''
    (no budget, no ban check, no one credited)."""
    queue_steering_message("C1", "1.1", "[SYSTEM: background job `j1` finished. Last output:]\n\nok",
                           user_id="", message_ts="", owner="U7")
    _run_turn(mocks)

    assert turn.run_agent.call_count == 2
    kw = turn.AgentDeps.call_args_list[1].kwargs
    assert (kw["user_id"], kw["on_behalf_of"]) == ("AUTOMATED", "U7")


def test_a_stranded_system_note_naming_no_owner_runs_for_the_ending_turns_person(mocks):
    queue_steering_message("C1", "1.1", "[SYSTEM: the person clicked I'm done]", user_id="", message_ts="")
    _run_turn(mocks)

    kw = turn.AgentDeps.call_args_list[1].kwargs
    assert (kw["user_id"], kw["on_behalf_of"]) == ("AUTOMATED", "U1")


def test_a_stranded_message_is_given_to_hold_turn_before_its_own_turn(mocks, monkeypatch):
    """Steering skips private_hooks.hold_turn because it joins a turn already going; a
    message left over becomes a new turn, and must be asked about like any other."""
    held = []
    monkeypatch.setattr(shared, "_private_hooks", types.SimpleNamespace(
        hold_turn=lambda client, event, ch, th: held.append(event["user"]) or event["user"] == "U_FLAGGED"))
    queue_steering_message("C1", "1.1", "do the thing for me", "U_FLAGGED", "222.222")
    queue_steering_message("C1", "1.1", "and me", "U2", "223.223")

    _run_turn(mocks)

    assert held == ["U_FLAGGED", "U2"]
    assert [c.args[1].user_id for c in turn.run_agent.call_args_list] == ["U1", "U2"]


def test_stop_drops_what_was_queued_before_it_but_answers_what_came_after(mocks):
    from agent import stop_store

    def fake_run_agent(text, deps, **kwargs):
        if text == "do X":
            # Sent while the model was mid-request, so no tool result folded it in...
            queue_steering_message("C1", "1.1", "also do Y", "U1", "112.000")
            time.sleep(0.01)
            stop_store.request_stop("C1", "1.1")  # ...then !stop, before the next tool.
            time.sleep(0.01)
            queue_steering_message("C1", "1.1", "now do Z instead", "U1", "113.000")
            deps.should_skip = True
            deps.halt_reason = "!stop requested"
        return SimpleNamespace(output="", all_messages=lambda: ["request"])

    turn.run_agent.side_effect = fake_run_agent
    _run_turn(mocks, text="do X")

    assert [c.args[0] for c in turn.run_agent.call_args_list] == ["do X", "now do Z instead"]


def test_stop_before_a_held_turn_started_drops_what_was_steered_into_it(mocks):
    """The handler's turn never ran (private_hooks held it), so no run ended 'stopped':
    a !stop sent after a message was steered into its reservation still covers that message."""
    from agent import stop_store

    reserved_at = shared.steer_or_reserve(mocks.client, mocks.logger, "C1", "1.1", "first", "U1", "1.2")
    shared.steer_or_reserve(mocks.client, mocks.logger, "C1", "1.1", "also do Y", "U2", "1.3")
    time.sleep(0.01)
    stop_store.request_stop("C1", "1.1")
    time.sleep(0.01)
    shared.steer_or_reserve(mocks.client, mocks.logger, "C1", "1.1", "now do Z instead", "U2", "1.4")

    turn.release_reservation(client=mocks.client, logger=mocks.logger, channel_id="C1", thread_ts="1.1",
                             reserved_at=reserved_at, say=mocks.say, say_stream=mocks.say_stream)

    assert [c.args[0] for c in turn.run_agent.call_args_list] == ["now do Z instead"]


def test_stop_while_the_reply_was_being_saved_drops_what_was_queued_before_it(mocks, monkeypatch):
    """A !stop after the reply went out (during history saving) doesn't end the run
    'stopped', but the message queued just before it was still meant to be stopped."""
    from agent import stop_store

    def observe(messages, deps):
        queue_steering_message("C1", "1.1", "also do Y", "U1", "112.000")
        time.sleep(0.01)
        stop_store.request_stop("C1", "1.1")
        return messages

    import agent.observational_memory as om
    monkeypatch.setattr(om, "maybe_observe", observe)
    _run_turn(mocks, text="do X")

    assert [c.args[0] for c in turn.run_agent.call_args_list] == ["do X"]


# --- directives ------------------------------------------------------------------------

def _watch_prompt(text: str) -> str:
    from agent import triggers

    captured = {}
    trigger = {"id": "w1", "kind": "channel_message", "channel_id": "C0WATCH", "user_id": "UOWNER0001",
               "origin_channel": "C1", "origin_thread": "1.1", "prompt": "summarize it",
               "filter": {}, "reply_in_thread": False}
    client = MagicMock()
    client.chat_getPermalink.return_value = {"permalink": "https://x/p1"}

    def fake_dispatch(channel, thread, user, banner, prompt, owner_id="", steered_by=""):
        captured["prompt"] = prompt

    with patch.object(triggers, "_spawn", lambda fn: fn()), \
         patch("agent.background_jobs_poller._dispatch_wake", fake_dispatch):
        triggers._fire_watch(client, trigger, "1700000001.000200", "", "UTHIRD0001", text)
    return captured["prompt"]


def test_tags_in_a_watched_strangers_message_are_not_directives_for_the_owners_turn(mocks, a_known_tag):
    # zzz isn't a tag (it ended every fire with "Invalid tag"); luna is one (a_known_tag).
    prompt = _watch_prompt("urgent [!WITH:zzz] [!WITH:luna] [!FAST] [!DEBUG] please look")

    outcome = turn.run_agent_turn(
        client=mocks.client, say_stream=mocks.say_stream, say=mocks.say, logger=mocks.logger,
        channel_id="C1", thread_ts="1.1", message_ts="5.5", user_id="AUTOMATED", on_behalf_of="UOWNER0001",
        user_token=None, text=prompt, history=None,
    )

    assert outcome == "ok"
    kw = turn.AgentDeps.call_args.kwargs
    assert kw["provider_tag_filter"] is None and kw["fast"] is False and kw["debug_timer"] is None


# --- restarts ----------------------------------------------------------------------------

def test_a_turn_is_not_resumed_in_a_channel_tagged_no_agents_as_members(monkeypatch):
    from agent import rfc_tags
    from agent.inflight_runs import record_start
    from thread_context import conversation_store

    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agents-as-members--!"}}
    record_start("C1", "1.1", message_ts="111.111", user_id="U1", text="hello", is_slack=True)
    record_start("C2", "2.2", message_ts="222.222", user_id="U1", text="hello", is_slack=True)
    client, calls = Mock(), []
    monkeypatch.setattr(turn, "run_agent_turn", lambda **kw: calls.append(kw))
    monkeypatch.setattr(conversation_store, "get_history", lambda c, t: [])

    turn.resume_orphaned_runs(client, Mock())
    _wait_for(calls)
    time.sleep(0.05)

    assert [c["channel_id"] for c in calls] == ["C2"]
    assert [c.kwargs["channel"] for c in client.chat_postMessage.call_args_list] == ["C2"]


def test_a_resumed_turn_that_fails_says_so_in_the_thread(mocks):
    from agent.inflight_runs import record_start

    record_start("C1", "1.1", message_ts="111.111", user_id="U1", text="hello", is_slack=True)
    turn.run_agent.side_effect = RuntimeError("boom")
    turn.resume_orphaned_runs(mocks.client, mocks.logger)
    for _ in range(100):
        if mocks.client.chat_postMessage.call_count >= 2:
            break
        time.sleep(0.01)

    texts = [c.kwargs["text"] for c in mocks.client.chat_postMessage.call_args_list]
    assert texts[0] == turn._RESUME_NOTICE
    assert len(texts) == 2 and "restarted" not in texts[1]


def test_the_in_flight_record_is_cleared_once_the_reply_is_posted(mocks, monkeypatch):
    """A restart after the reply went out (during the observational memory call, say)
    used to answer the message a second time."""
    from agent import inflight_runs

    seen = {}

    def observe(messages, deps):
        seen["reply_posted"] = mocks.say_stream.return_value.append.called
        seen["record"] = inflight_runs.current("C1", "1.1")
        return messages

    import agent.observational_memory as om
    monkeypatch.setattr(om, "maybe_observe", observe)
    _run_turn(mocks)

    assert seen == {"reply_posted": True, "record": None}


# --- a stop while the reply was being written ----------------------------------------

def test_a_stopped_reply_given_through_the_output_tool_is_left_out_of_history(monkeypatch):
    from pydantic_ai import Agent, RunContext
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.output import TextOutput, ToolOutput

    def reply(ctx: RunContext, response: str, emoji_name: str = "wave") -> str:
        return response

    def model(messages, info):
        return ModelResponse(parts=[ToolCallPart("text_only_response",
                                                 {"emoji_name": "wave", "response": "hey there SECRET-ANSWER"})])

    def plain(text: str) -> str:
        return text

    agent = Agent(output_type=[TextOutput(plain), ToolOutput(reply, name="text_only_response")])
    result = agent.run_sync("hi", model=FunctionModel(model))
    assert result.output == "hey there SECRET-ANSWER"

    monkeypatch.setattr("agent.stop_store.stop_requested_for", lambda *a, **k: True)
    deps = SimpleNamespace(should_skip=False, channel_id="C1", thread_ts="1.0", run_started_at=0.0, halt_reason="")
    kept = turn._drop_reply_if_stopped(result, deps).all_messages()

    assert deps.should_skip
    assert "SECRET-ANSWER" not in repr(kept)
    assert len(kept) == 1  # the person's own message stays
