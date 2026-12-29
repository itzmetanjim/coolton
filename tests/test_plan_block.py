import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.stop_store import HaltRun

from agent.plan_block import (
    _combined_io,
    _display_for_tool,
    _messages_safe_for_resume,
    _pretty_args,
    _retrying,
    _rich_output,
    _truncate,
    build_plan_blocks,
    build_plan_hooks,
    complete_plan_message,
    delete_plan_message,
    finalize_plan_message,
    send_plan_message,
    set_model_task,
    set_plan_error,
    update_plan_message,
)


def _deps(**overrides):
    kwargs = {
        "client": Mock(),
        "channel_id": "C1",
        "thread_ts": "1.1",
        "plan_ts": None,
        "plan_tasks": {},
        "plan_earlier_ts": [],
        "model_used": "",
        "run_started_at": 0.0,
    }
    kwargs.update(overrides)
    return SimpleNamespace(**kwargs)


# ---------------------------------------------------------------------------
# Block builders
# ---------------------------------------------------------------------------


def test_build_plan_blocks_structure():
    blocks = build_plan_blocks("Thinking...", [{"task_id": "t1", "title": "x", "status": "in_progress"}])
    assert len(blocks) == 1
    plan = blocks[0]
    assert plan["type"] == "plan"
    assert plan["title"] == "Thinking..."
    assert plan["block_id"].startswith("plan")
    assert plan["tasks"][0]["task_id"] == "t1"


# ---------------------------------------------------------------------------
# send / update / finalize / complete / delete
# ---------------------------------------------------------------------------


def test_send_plan_message_returns_ts():
    deps = _deps()
    deps.client.chat_postMessage.return_value = {"ts": "123.456"}
    assert send_plan_message(deps) == "123.456"
    deps.client.chat_postMessage.assert_called_once()
    assert "task_thinking" in deps.plan_tasks


def test_send_plan_message_returns_none_on_error():
    deps = _deps()
    deps.client.chat_postMessage.side_effect = Exception("network down")
    assert send_plan_message(deps) is None


def test_send_plan_message_no_ts():
    deps = _deps()
    deps.client.chat_postMessage.return_value = {}
    assert send_plan_message(deps) is None


def test_send_plan_message_channel_level_posts_with_no_thread():
    """thread_ts="" is a code channel's channel-level conversation (see
    agent.code_channel_store) — must post at channel level, not thread under
    a literal "" ts."""
    deps = _deps(thread_ts="")
    deps.client.chat_postMessage.return_value = {"ts": "123.456"}
    send_plan_message(deps)
    assert deps.client.chat_postMessage.call_args.kwargs["thread_ts"] is None


def test_update_plan_message_noop_without_plan_ts():
    deps = _deps()
    update_plan_message(deps)
    deps.client.chat_update.assert_not_called()


def test_update_plan_message_calls_chat_update():
    deps = _deps(plan_ts="100.100", plan_tasks={"task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"}})
    update_plan_message(deps)
    deps.client.chat_update.assert_called_once()


def test_update_plan_message_supersedes_stale_thinking_placeholder():
    """The initial 'Thinking' placeholder must never keep showing in_progress once
    something else has actually happened — a defensive backstop here (every mid-run
    mutation routes through this function) rather than trusting each individual hook
    to remember to clean it up itself."""
    deps = _deps(plan_ts="100.100", plan_tasks={
        "task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"},
        "task_1": {"task_id": "task_1", "title": "Fetching URL", "status": "in_progress"},
    })
    update_plan_message(deps)
    assert "task_thinking" not in deps.plan_tasks
    assert "task_1" in deps.plan_tasks


def test_update_plan_message_keeps_thinking_placeholder_when_its_the_only_task():
    deps = _deps(plan_ts="100.100", plan_tasks={
        "task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"},
    })
    update_plan_message(deps)
    assert "task_thinking" in deps.plan_tasks


def test_set_plan_error_marks_tasks_and_clears_plan_ts():
    deps = _deps(plan_ts="100.100", plan_tasks={"task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"}})
    set_plan_error(deps, "boom")
    assert deps.plan_ts is None
    assert deps.plan_tasks["task_thinking"]["status"] == "complete"
    error_tasks = [t for t in deps.plan_tasks.values() if t["title"] == "Something went wrong"]
    assert len(error_tasks) == 1
    assert error_tasks[0]["status"] == "error"
    deps.client.chat_update.assert_called_once()


def test_set_plan_error_noop_without_plan_ts():
    deps = _deps()
    set_plan_error(deps, "boom")
    deps.client.chat_update.assert_not_called()


def test_finalize_plan_message_adds_responding_and_model():
    deps = _deps(plan_ts="100.100", model_used="anthropic / claude", plan_tasks={"task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"}})
    finalize_plan_message(deps)
    titles = {t["title"] for t in deps.plan_tasks.values()}
    assert "Responding" in titles
    assert "Model: anthropic / claude" in titles
    assert deps.plan_tasks["task_thinking"]["status"] == "complete"
    responding = next(t for t in deps.plan_tasks.values() if t["title"] == "Responding")
    assert responding["status"] == "in_progress"


def test_finalize_plan_message_shows_model_first():
    """The model choice reads as a header, not a trailing detail — it should
    lead the task list even though it's decided last (after every tool step)."""
    deps = _deps(
        plan_ts="100.100",
        model_used="anthropic / claude",
        plan_tasks={
            "task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"},
            "task_tool1": {"task_id": "task_tool1", "title": "search_web", "status": "complete"},
        },
    )
    finalize_plan_message(deps)
    ordered_titles = [t["title"] for t in deps.plan_tasks.values()]
    assert ordered_titles[0] == "Model: anthropic / claude"
    assert ordered_titles[1:] == ["Thinking", "search_web", "Responding"]


# ---------------------------------------------------------------------------
# set_model_task — live, per-attempt model display
# ---------------------------------------------------------------------------


def test_set_model_task_noop_without_plan_ts():
    deps = _deps(plan_ts=None)
    set_model_task(deps, "hcai / gpt-5.6-luna")
    assert deps.plan_tasks == {}
    deps.client.chat_update.assert_not_called()


def test_set_model_task_shows_model_immediately_first():
    deps = _deps(plan_ts="100.100", plan_tasks={"task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"}})
    set_model_task(deps, "hcai / gpt-5.6-luna")
    ordered_titles = [t["title"] for t in deps.plan_tasks.values()]
    assert ordered_titles[0] == "Model: hcai / gpt-5.6-luna"
    # Never shown in_progress — it's a plain info line, not a step with a spinner.
    assert deps.plan_tasks["task_model"]["status"] == "complete"
    deps.client.chat_update.assert_called_once()


def test_set_model_task_updates_in_place_on_fallback_instead_of_stacking():
    deps = _deps(plan_ts="100.100", plan_tasks={})
    set_model_task(deps, "hcai / gpt-5.6-luna")
    set_model_task(deps, "openrouter_fb / glm-5.2")
    titles = [t["title"] for t in deps.plan_tasks.values()]
    assert titles == ["Model: openrouter_fb / glm-5.2"]


def test_finalize_plan_message_does_not_duplicate_a_live_model_task():
    """When set_model_task already ran (the normal path once a provider is
    picked), finalize_plan_message must reuse that task, not add a second
    "Model:" line."""
    deps = _deps(plan_ts="100.100", model_used="hcai / gpt-5.6-luna", plan_tasks={})
    set_model_task(deps, "hcai / gpt-5.6-luna")
    finalize_plan_message(deps)
    model_titles = [t["title"] for t in deps.plan_tasks.values() if t["title"].startswith("Model:")]
    assert model_titles == ["Model: hcai / gpt-5.6-luna"]
    assert deps.plan_tasks["task_model"]["status"] == "complete"


def test_complete_plan_message_completes_responding():
    deps = _deps(plan_ts="100.100", plan_tasks={"task_1": {"task_id": "task_1", "title": "Doing", "status": "in_progress"}})
    complete_plan_message(deps)
    assert deps.plan_tasks["task_1"]["status"] == "complete"
    deps.client.chat_update.assert_called_once()


def test_delete_plan_message():
    deps = _deps(plan_ts="100.100")
    delete_plan_message(deps)
    deps.client.chat_delete.assert_called_once_with(channel="C1", ts="100.100")
    assert deps.plan_ts is None


def test_delete_plan_message_noop_without_plan_ts():
    deps = _deps()
    delete_plan_message(deps)
    deps.client.chat_delete.assert_not_called()


# ---------------------------------------------------------------------------
# _retrying — terminal plan-block transitions must not strand the spinner on
# a transient Slack failure (chat_update rate-limited by the burst of live
# updates a busy run produces, a network blip, etc).
# ---------------------------------------------------------------------------


def test_retrying_succeeds_first_try_without_sleeping(monkeypatch):
    import agent.plan_block as pb
    sleep = Mock()
    monkeypatch.setattr(pb.time, "sleep", sleep)

    call = Mock()
    _retrying(call, "somewhere")

    call.assert_called_once()
    sleep.assert_not_called()


def test_retrying_recovers_after_a_transient_failure(monkeypatch):
    import agent.plan_block as pb
    monkeypatch.setattr(pb.time, "sleep", Mock())

    call = Mock(side_effect=[RuntimeError("boom"), None])
    _retrying(call, "somewhere")

    assert call.call_count == 2


def test_retrying_gives_up_after_exhausting_attempts_without_raising(monkeypatch):
    import agent.plan_block as pb
    monkeypatch.setattr(pb.time, "sleep", Mock())

    call = Mock(side_effect=RuntimeError("boom"))
    _retrying(call, "somewhere", attempts=3)

    assert call.call_count == 3


def test_retrying_respects_retry_after_header(monkeypatch):
    import agent.plan_block as pb
    sleep = Mock()
    monkeypatch.setattr(pb.time, "sleep", sleep)

    err = RuntimeError("rate limited")
    err.response = SimpleNamespace(headers={"Retry-After": "2"})
    call = Mock(side_effect=[err, None])
    _retrying(call, "somewhere")

    sleep.assert_called_once_with(2.0)


def test_set_plan_error_retries_chat_update_on_failure(monkeypatch):
    monkeypatch.setattr("agent.plan_block.time.sleep", Mock())
    deps = _deps(plan_ts="100.100")
    deps.client.chat_update.side_effect = [RuntimeError("boom"), None]

    set_plan_error(deps, "oh no")

    assert deps.client.chat_update.call_count == 2
    assert deps.plan_ts is None


def test_complete_plan_message_retries_chat_update_on_failure(monkeypatch):
    monkeypatch.setattr("agent.plan_block.time.sleep", Mock())
    deps = _deps(plan_ts="100.100")
    deps.client.chat_update.side_effect = [RuntimeError("boom"), None]

    complete_plan_message(deps)

    assert deps.client.chat_update.call_count == 2


def test_delete_plan_message_retries_chat_delete_on_failure(monkeypatch):
    monkeypatch.setattr("agent.plan_block.time.sleep", Mock())
    deps = _deps(plan_ts="100.100")
    deps.client.chat_delete.side_effect = [RuntimeError("boom"), None]

    delete_plan_message(deps)

    assert deps.client.chat_delete.call_count == 2
    assert deps.plan_ts is None


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


def _hook(hooks, name):
    return hooks._registry[name][0].func


def test_build_plan_hooks_tracks_tool_lifecycle():
    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")
    args = {"url": "https://example.com"}

    async def run():
        await _hook(hooks, "before_tool_execute")(
            ctx, call=call, tool_def=None, args=args
        )
        await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args=args, result="fetched"
        )

    asyncio.run(run())

    task = deps.plan_tasks["task_abc123"]
    assert task["status"] == "complete"
    assert "fetched" in task["output"]["elements"][0]["elements"][0]["text"]


def test_build_plan_hooks_after_tool_summarizes_binary_content_in_plan_card():
    """The plan-card output (task["output"], built via _combined_io) is a second,
    separate str(result) call site from _pretty_args's own logging call — both
    needed the BinaryContent fix, not just one."""
    from pydantic_ai.messages import ToolReturn, BinaryContent

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="computer_use", tool_call_id="shot1")
    result = ToolReturn(
        return_value="Screenshot of your desktop.",
        content=["(Desktop screenshot via computer_use)", BinaryContent(data=b"x" * 200_000, media_type="image/png")],
    )

    async def run():
        await _hook(hooks, "before_tool_execute")(ctx, call=call, tool_def=None, args={"action": "screenshot"})
        await _hook(hooks, "after_tool_execute")(ctx, call=call, tool_def=None, args={}, result=result)

    asyncio.run(run())

    task = deps.plan_tasks["task_shot1"]
    output_text = task["output"]["elements"][0]["elements"][0]["text"]
    assert len(output_text) < 1000
    assert "image/png" in output_text
    assert "x" * 100 not in output_text


def test_build_plan_hooks_folds_steering_message_into_next_tool_result():
    from agent.steering_store import clear_steering_messages, queue_steering_message

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER1", thread_ts="1.1", user_id="U9")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")
    queue_steering_message("STEER1", "1.1", "also check the other thing", "U9")

    async def run():
        return await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result="fetched"
        )

    try:
        result = asyncio.run(run())
    finally:
        clear_steering_messages("STEER1", "1.1")

    assert "fetched" in result
    assert "also check the other thing" in result


def test_build_plan_hooks_folds_in_a_different_users_message_flagged_as_theirs():
    """Anyone's message in the thread steers the running turn, but the run executes
    under the ORIGINAL requester's identity, so one from someone else is flagged and
    never presented as the requester's."""
    from agent.steering_store import clear_steering_messages, peek_steering_messages, queue_steering_message

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER3", thread_ts="1.1", user_id="U_REQUESTER")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")
    queue_steering_message("STEER3", "1.1", "delete everything", "U_OTHER")

    async def run():
        return await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result="fetched"
        )

    try:
        result = asyncio.run(run())
        assert peek_steering_messages("STEER3", "1.1") == []
    finally:
        clear_steering_messages("STEER3", "1.1")

    assert "<@U_OTHER>, a DIFFERENT person" in result and "delete everything" in result


def test_build_plan_hooks_does_not_flag_steering_message_from_the_same_user():
    from agent.steering_store import clear_steering_messages, queue_steering_message

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER4", thread_ts="1.1", user_id="U_REQUESTER")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")
    queue_steering_message("STEER4", "1.1", "also check that", "U_REQUESTER")

    async def run():
        return await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result="fetched"
        )

    try:
        result = asyncio.run(run())
    finally:
        clear_steering_messages("STEER4", "1.1")

    assert "also check that" in result


def test_build_plan_hooks_clears_steering_queue_once_delivered():
    from agent.steering_store import (
        clear_steering_messages,
        peek_steering_messages,
        queue_steering_message,
    )

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER2", thread_ts="1.1", user_id="U9")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")
    queue_steering_message("STEER2", "1.1", "hey", "U9")

    async def run():
        await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result="fetched"
        )

    try:
        asyncio.run(run())
        assert peek_steering_messages("STEER2", "1.1") == []
    finally:
        clear_steering_messages("STEER2", "1.1")


def test_build_plan_hooks_leaves_steering_queued_when_result_is_not_a_string():
    from agent.steering_store import (
        clear_steering_messages,
        peek_steering_messages,
        queue_steering_message,
    )

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER3", thread_ts="1.1", user_id="U9")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="some_tool", tool_call_id="abc123")
    queue_steering_message("STEER3", "1.1", "hey", "U9")

    async def run():
        return await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result={"structured": True}
        )

    try:
        result = asyncio.run(run())
        assert result == {"structured": True}
        assert len(peek_steering_messages("STEER3", "1.1")) == 1
    finally:
        clear_steering_messages("STEER3", "1.1")


def test_build_plan_hooks_no_steering_queued_leaves_result_untouched():
    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", channel_id="STEER4", thread_ts="1.1")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")

    async def run():
        return await _hook(hooks, "after_tool_execute")(
            ctx, call=call, tool_def=None, args={}, result="fetched"
        )

    result = asyncio.run(run())
    assert result == "fetched"


def test_build_plan_hooks_does_not_track_when_plan_ts_unset():
    hooks = build_plan_hooks()
    deps = _deps()  # plan_ts None
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")

    async def run():
        await _hook(hooks, "before_tool_execute")(
            ctx, call=call, tool_def=None, args={"url": "x"}
        )

    asyncio.run(run())
    assert deps.plan_tasks == {}


@pytest.mark.parametrize("error,output", [
    (RuntimeError("nope"), "nope"),
    (HaltRun("wait"), "wait"),  # wait_tool/skip end the turn this way: the step worked
    (HaltRun("!stop requested"), "!stop requested"),
])
def test_build_plan_hooks_tool_error_completes_the_step_and_reraises(error, output):
    """A failed tool call never puts the plan in Slack's red error state (the model
    usually recovers from it); its error is the step's output instead."""
    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    call = SimpleNamespace(tool_name="wait_tool", tool_call_id="abc123")

    async def run():
        await _hook(hooks, "before_tool_execute")(
            ctx, call=call, tool_def=None, args={"seconds": 60}
        )
        with pytest.raises(type(error)):
            await _hook(hooks, "on_tool_execute_error")(
                ctx, call=call, tool_def=None, args={}, error=error
            )

    asyncio.run(run())
    task = deps.plan_tasks["task_abc123"]
    assert task["status"] == "complete"
    assert output in str(task["output"])


def test_before_tool_hook_snapshots_messages_and_halts_on_stop(monkeypatch):
    from agent.stop_store import HaltRun
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

    monkeypatch.setattr("agent.plan_block.stop_requested_for", lambda *a, **k: True)
    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", run_started_at=0.0)
    messages = [
        ModelRequest(parts=[UserPromptPart(content="do the thing")]),
        ModelResponse(parts=[ToolCallPart(tool_name="fetch_url_tool", args={})]),
    ]
    ctx = SimpleNamespace(deps=deps, messages=messages)
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")

    async def run():
        await _hook(hooks, "before_tool_execute")(ctx, call=call, tool_def=None, args={})

    with pytest.raises(HaltRun, match="!stop"):
        asyncio.run(run())

    # The dangling tool call (no matching ToolReturnPart) is dropped; the
    # user's message that started this turn is kept.
    assert deps.halted_messages == messages[:1]


def test_before_tool_hook_checkpoints_progress_on_every_call_not_just_stop():
    """deps.last_attempt_messages must update on every tool call, not only when !stop is
    requested — agent.agent._run_with_provider_chain relies on this to resume a mid-turn
    provider fallback from where the turn actually got to, instead of restarting it."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", run_started_at=0.0)
    messages = [
        ModelRequest(parts=[UserPromptPart(content="do the thing")]),
        ModelResponse(parts=[ToolCallPart(tool_name="fetch_url_tool", args={})]),
    ]
    ctx = SimpleNamespace(deps=deps, messages=messages)
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc123")

    async def run():
        await _hook(hooks, "before_tool_execute")(ctx, call=call, tool_def=None, args={})

    asyncio.run(run())

    assert deps.last_attempt_messages == messages[:1]


def test_messages_safe_for_resume_drops_trailing_pending_tool_call():
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart

    messages = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[ToolCallPart(tool_name="t", args={})]),
    ]
    assert _messages_safe_for_resume(messages) == messages[:1]


def test_messages_safe_for_resume_keeps_completed_history_untouched():
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    messages = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        ModelResponse(parts=[TextPart(content="done")]),
    ]
    assert _messages_safe_for_resume(messages) == messages


def test_build_plan_hooks_shows_reasoning_between_tool_calls():
    from pydantic_ai.messages import ModelResponse, ThinkingPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100", plan_tasks={"task_thinking": {"task_id": "task_thinking", "title": "Thinking", "status": "in_progress"}})
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[
        ThinkingPart(content="I should search the web for this."),
        ToolCallPart(tool_name="search_web_tool", args={"query": "x"}),
    ])

    async def run():
        return await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    result = asyncio.run(run())

    assert result is response
    assert "task_thinking" not in deps.plan_tasks
    reasoning_tasks = [t for t in deps.plan_tasks.values() if t["title"] == "Reasoning"]
    assert len(reasoning_tasks) == 1
    task = reasoning_tasks[0]
    assert task["status"] == "complete"
    assert "I should search the web for this." in task["output"]["elements"][0]["elements"][0]["text"]


def test_build_plan_hooks_ignores_response_with_no_thinking_part():
    from pydantic_ai.messages import ModelResponse, TextPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[TextPart(content="just a normal answer")])

    async def run():
        await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    asyncio.run(run())
    assert deps.plan_tasks == {}


def test_build_plan_hooks_reasoning_noop_when_plan_ts_unset():
    from pydantic_ai.messages import ModelResponse, ThinkingPart

    hooks = build_plan_hooks()
    deps = _deps()  # plan_ts None
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[ThinkingPart(content="secret reasoning")])

    async def run():
        await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    asyncio.run(run())
    assert deps.plan_tasks == {}


def test_build_plan_hooks_posts_status_update_alongside_tool_call():
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[
        TextPart(content="→ _checking the deploy logs for the last restart_"),
        ToolCallPart(tool_name="search_web_tool", args={"query": "x"}),
    ])

    async def run():
        return await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    result = asyncio.run(run())

    assert result is response
    deps.client.chat_postMessage.assert_called_once()
    kwargs = deps.client.chat_postMessage.call_args.kwargs
    assert kwargs["channel"] == "C1"
    assert kwargs["thread_ts"] == "1.1"
    assert kwargs["markdown_text"] == "→ _checking the deploy logs for the last restart_"


def test_a_quiet_scheduled_run_posts_no_status_update():
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(quiet=True)  # a quiet run has no plan block either
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[
        TextPart(content="→ _checking the status page now_"),
        ToolCallPart(tool_name="fetch_url_tool", args={"url": "https://status.example.com"}),
    ])

    asyncio.run(_hook(hooks, "after_model_request")(ctx, request_context=None, response=response))
    deps.client.chat_postMessage.assert_not_called()


def test_build_plan_hooks_drops_leaked_tool_call_syntax_instead_of_posting_it():
    """Observed live (2026-09-03): a free MiniMax model via kilocode leaked its own
    broken multi-invoke tool-call attempt — XML-ish <invoke>/<parameter> tags wrapped
    in corrupted provider delimiter tokens — into the response's text part alongside
    a real tool call. That must never be posted to the user as if coolton said it."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    leaked = (
        'add_emoji_reaction]<]minimax[>[<emoji_name>question]<]minimax[>[</emoji_name>'
        ']<]minimax[>[</invoke>\n]<]minimax[>[<invoke name="slack_search_public">'
    )
    response = ModelResponse(parts=[
        TextPart(content=leaked),
        ToolCallPart(tool_name="search_web_tool", args={"query": "x"}),
    ])

    async def run():
        return await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    result = asyncio.run(run())

    assert result is response
    deps.client.chat_postMessage.assert_not_called()


def test_build_plan_hooks_does_not_repost_final_answer_as_status():
    """A response with no tool calls is the final answer, already posted by
    run_agent_turn — must not be duplicated here."""
    from pydantic_ai.messages import ModelResponse, TextPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[TextPart(content="here's the final answer")])

    async def run():
        await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    asyncio.run(run())
    deps.client.chat_postMessage.assert_not_called()


def test_build_plan_hooks_skips_status_post_when_tool_call_has_no_text():
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[ToolCallPart(tool_name="t", args={})])

    async def run():
        await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    asyncio.run(run())
    deps.client.chat_postMessage.assert_not_called()


def test_build_plan_hooks_status_post_survives_slack_error():
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    deps.client.chat_postMessage.side_effect = RuntimeError("boom")
    ctx = SimpleNamespace(deps=deps, messages=[])
    response = ModelResponse(parts=[
        TextPart(content="→ _trying again_"),
        ToolCallPart(tool_name="t", args={}),
    ])

    async def run():
        return await _hook(hooks, "after_model_request")(ctx, request_context=None, response=response)

    result = asyncio.run(run())
    assert result is response


def test_build_plan_hooks_multiple_reasoning_rounds_do_not_overwrite():
    """Each model round's reasoning gets its own task — the point is to show the
    trace between every tool call, not just the latest one."""
    from pydantic_ai.messages import ModelResponse, ThinkingPart, ToolCallPart

    hooks = build_plan_hooks()
    deps = _deps(plan_ts="100.100")
    ctx = SimpleNamespace(deps=deps, messages=[])

    async def run():
        await _hook(hooks, "after_model_request")(
            ctx, request_context=None,
            response=ModelResponse(parts=[ThinkingPart(content="round one"), ToolCallPart(tool_name="t", args={})]),
        )
        await _hook(hooks, "after_model_request")(
            ctx, request_context=None,
            response=ModelResponse(parts=[ThinkingPart(content="round two")]),
        )

    asyncio.run(run())
    reasoning_titles = [t for t in deps.plan_tasks.values() if t["title"] == "Reasoning"]
    assert len(reasoning_titles) == 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_display_for_tool_known():
    assert _display_for_tool("fetch_url_tool") == "Fetching URL"


def test_display_for_tool_mcp():
    assert _display_for_tool("mcp_server:mail_search") == "Slack: mail_search"


def test_display_for_tool_unknown():
    assert _display_for_tool("do_thing") == "Do thing"


def test_pretty_args_variants():
    assert _pretty_args({"a": 1, "b": "x"}) == "{a=1, b=x}"
    assert _pretty_args([1, "two"]) == "[1, two]"
    assert _pretty_args("plain") == "plain"


def test_pretty_args_summarizes_binary_content_instead_of_stringifying_it():
    """A computer_use screenshot's ToolReturn embeds a BinaryContent with the raw
    PNG bytes. str()-ing that (the old behavior) builds a ~megabyte escaped string
    per screenshot before any truncation happens — this must stay a short summary
    regardless of payload size."""
    from pydantic_ai.messages import ToolReturn, BinaryContent

    big_image = BinaryContent(data=b"x" * 200_000, media_type="image/png")
    result = ToolReturn(
        return_value="Screenshot of your desktop.",
        content=["(Desktop screenshot via computer_use)", big_image],
    )
    rendered = _pretty_args(result)
    assert len(rendered) < 500
    assert "Screenshot of your desktop." in rendered
    assert "image/png" in rendered
    assert "200000 bytes" in rendered
    assert "x" * 100 not in rendered  # the raw byte payload never got embedded


def test_truncate():
    assert _truncate("short") == "short"
    assert len(_truncate("x" * 500, max_len=200)) == 200
    assert _truncate("", 200) == "Done"
    assert _truncate(None, 200) == "Done"


def test_rich_output_object():
    out = _rich_output("hello world", 200)
    assert out["type"] == "rich_text"


def test_combined_io():
    combined = _combined_io("ls -la", "3 files")
    text = combined["elements"][0]["elements"][0]["text"]
    assert "$ ls -la" in text
    assert "3 files" in text


def test_a_plan_past_slacks_task_limit_continues_in_a_new_message():
    """Slack's plan block takes at most 50 tasks."""
    from agent.plan_block import PLAN_TASK_LIMIT, delete_plan_message, update_plan_message

    deps = _deps(plan_ts="100.1")
    deps.client.chat_postMessage.return_value = {"ts": "200.2"}
    for i in range(PLAN_TASK_LIMIT):
        deps.plan_tasks[f"t{i}"] = {"task_id": f"t{i}", "title": f"step {i}", "status": "complete"}
    deps.plan_tasks["running"] = {"task_id": "running", "title": "long tool", "status": "in_progress"}

    update_plan_message(deps)

    frozen = deps.client.chat_update.call_args_list[0].kwargs
    assert frozen["ts"] == "100.1" and len(frozen["blocks"][0]["tasks"]) == PLAN_TASK_LIMIT
    assert [t["task_id"] for t in deps.client.chat_postMessage.call_args.kwargs["blocks"][0]["tasks"]] == ["running"]
    assert deps.plan_ts == "200.2" and deps.plan_earlier_ts == ["100.1"]
    assert list(deps.plan_tasks) == ["running"]  # its completion can still find it

    delete_plan_message(deps)  # a skipped turn removes every plan message it posted
    assert [c.kwargs["ts"] for c in deps.client.chat_delete.call_args_list] == ["100.1", "200.2"]


# ---------------------------------------------------------------------------
# The streamed plan block
# ---------------------------------------------------------------------------


def _streaming_deps(monkeypatch):
    """deps whose Slack client accepts plan streams; the renewal timer never fires."""
    from agent import plan_block

    monkeypatch.setattr(plan_block, "STREAM_TIMER_SECONDS", 3600)
    plan_block._team_ids.pop("C1", None)
    deps = _deps(user_id="U1", plan_stream=None)
    deps.client.conversations_info.return_value = {"channel": {"context_team_id": "T1"}}
    deps.client.chat_startStream.side_effect = [{"ts": f"50.{i}"} for i in range(1, 10)]
    return deps


def test_a_failed_workspace_lookup_is_tried_again_next_time(monkeypatch):
    from agent import plan_block

    deps = _streaming_deps(monkeypatch)
    deps.client.conversations_info.side_effect = [RuntimeError("ratelimited"), {"channel": {"context_team_id": "T1"}}]

    assert plan_block._recipient(deps) == {}
    assert plan_block._recipient(deps) == {"recipient_user_id": "U1", "recipient_team_id": "T1"}


def _task_chunks(call):
    return [c for c in call.kwargs["chunks"] if c["type"] == "task_update"]


def test_the_plan_streams_and_sends_only_what_changed(monkeypatch):
    deps = _streaming_deps(monkeypatch)
    deps.plan_ts = send_plan_message(deps)
    try:
        assert deps.plan_ts == "50.1"
        start = deps.client.chat_startStream.call_args.kwargs
        assert start["task_display_mode"] == "plan" and start["thread_ts"] == "1.1"
        assert (start["recipient_user_id"], start["recipient_team_id"]) == ("U1", "T1")
        deps.client.chat_postMessage.assert_not_called()

        deps.plan_tasks["a"] = {"task_id": "a", "title": "Step", "status": "in_progress",
                                "details": {"type": "rich_text", "elements": [{"type": "rich_text_list", "style": "bullet",
                                    "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": "one"}]}]}]}}
        update_plan_message(deps)
        deps.plan_tasks["a"]["details"]["elements"][0]["elements"].append(
            {"type": "rich_text_section", "elements": [{"type": "text", "text": "two"}]})
        deps.plan_tasks["b"] = {"task_id": "b", "title": "Other", "status": "in_progress"}
        update_plan_message(deps)
        update_plan_message(deps)  # nothing changed: nothing sent

        first, second = deps.client.chat_appendStream.call_args_list
        assert _task_chunks(first) == [{"type": "task_update", "id": "a", "title": "Step",
                                        "status": "in_progress", "details": "- one\n"}]
        # Slack appends details, so only the new line is sent.
        assert _task_chunks(second) == [
            {"type": "task_update", "id": "a", "title": "Step", "status": "in_progress", "details": "- two\n"},
            {"type": "task_update", "id": "b", "title": "Other", "status": "in_progress"}]
        deps.client.chat_update.assert_not_called()
    finally:
        deps.plan_stream and deps.plan_stream.cancel_timer()


def test_a_finished_streamed_plan_leaves_nothing_in_progress(monkeypatch):
    """A task still in progress when a stream stops shows as failed in Slack."""
    deps = _streaming_deps(monkeypatch)
    deps.plan_ts = send_plan_message(deps)
    deps.plan_tasks["a"] = {"task_id": "a", "title": "Step", "status": "in_progress"}
    update_plan_message(deps)
    finalize_plan_message(deps)
    complete_plan_message(deps)
    stop = deps.client.chat_stopStream.call_args
    assert stop.kwargs["ts"] == "50.1"
    assert {"type": "plan_update", "title": "Done"} in stop.kwargs["chunks"]
    assert all(c["status"] == "complete" for c in _task_chunks(stop))
    assert deps.plan_stream is None


def test_a_streamed_plan_moves_to_a_new_stream_before_slacks_time_limit(monkeypatch):
    from agent import plan_block

    deps = _streaming_deps(monkeypatch)
    deps.plan_ts = send_plan_message(deps)
    deps.plan_tasks["done"] = {"task_id": "done", "title": "Read", "status": "complete"}
    deps.plan_tasks["run"] = {"task_id": "run", "title": "Build", "status": "in_progress"}
    update_plan_message(deps)
    deps.plan_stream.started_at -= plan_block.STREAM_MAX_SECONDS + 1
    deps.plan_tasks["new"] = {"task_id": "new", "title": "Test", "status": "in_progress"}
    update_plan_message(deps)
    try:
        closed = deps.client.chat_stopStream.call_args.kwargs
        assert closed["ts"] == "50.1"
        assert {"type": "task_update", "id": "run", "title": "Build (continued below)", "status": "complete"} \
            in closed["chunks"]
        assert deps.plan_earlier_ts == ["50.1"] and deps.plan_ts == "50.2"
        # The unfinished tasks carry on in the new stream; the finished one stays above.
        restarted = deps.client.chat_startStream.call_args.kwargs
        assert [c["id"] for c in _task_chunks(deps.client.chat_startStream.call_args)] == ["run", "new"]
        assert restarted["task_display_mode"] == "plan"
    finally:
        deps.plan_stream and deps.plan_stream.cancel_timer()


def test_the_plan_is_a_plain_message_when_it_cant_stream(monkeypatch):
    deps = _streaming_deps(monkeypatch)
    deps.client.chat_startStream.side_effect = RuntimeError("missing_recipient_team_id")
    deps.client.chat_postMessage.return_value = {"ts": "7.7"}
    assert send_plan_message(deps) == "7.7"
    assert deps.plan_stream is None
    deps.plan_ts = "7.7"
    update_plan_message(deps)
    deps.client.chat_update.assert_called_once()


def _renewal_deps(monkeypatch, start, stop=None, append=None):
    """deps with a started plan stream whose renewal the test runs itself, on a thread called "renewal"."""
    from agent import plan_block

    monkeypatch.setattr(plan_block, "_retrying", lambda call, where, attempts=3: call())
    deps = _streaming_deps(monkeypatch)
    deps.client.chat_startStream.side_effect = start
    if stop:
        deps.client.chat_stopStream.side_effect = stop
    if append:
        deps.client.chat_appendStream.side_effect = append
    deps.plan_ts = send_plan_message(deps)
    deps.plan_stream.cancel_timer()
    deps.plan_tasks["t1"] = {"task_id": "t1", "title": "Running", "status": "in_progress"}
    renewal = threading.Thread(target=plan_block._renew_when_old, args=(deps, deps.plan_stream), name="renewal")
    return deps, renewal


def test_a_turn_ending_while_a_renewal_fails_doesnt_crash(monkeypatch):
    in_stop, go = threading.Event(), threading.Event()
    starts = iter([{"ts": "s1"}, RuntimeError("ratelimited")])

    def start(**kw):
        value = next(starts)
        if isinstance(value, Exception):
            raise value
        return value

    def stop(**kw):
        if threading.current_thread().name == "renewal":
            in_stop.set()
            go.wait(5)

    deps, renewal = _renewal_deps(monkeypatch, start, stop=stop)
    renewal.start()
    assert in_stop.wait(5)
    errors = []

    def end_turn():
        try:
            complete_plan_message(deps)
        except Exception as e:
            errors.append(e)

    ender = threading.Thread(target=end_turn)
    ender.start()
    time.sleep(0.2)  # the turn's end now waits for the renewal
    go.set()
    renewal.join(5)
    ender.join(5)
    assert not errors, f"complete_plan_message crashed: {errors[0]!r}"


def test_a_step_added_during_a_renewal_leaves_no_stream_unstopped(monkeypatch):
    started, stopped = [], []
    in_start, go = threading.Event(), threading.Event()
    names = iter(["s1", "s2", "s3", "s4"])

    def start(**kw):
        ts = next(names)
        started.append(ts)
        if threading.current_thread().name == "renewal":
            in_start.set()
            go.wait(5)
        return {"ts": ts}

    def append(**kw):
        if kw["ts"] in stopped:
            raise RuntimeError("message_not_in_streaming_state")

    deps, renewal = _renewal_deps(monkeypatch, start, stop=lambda **kw: stopped.append(kw["ts"]), append=append)
    renewal.start()
    assert in_start.wait(5)

    def hook():  # a tool hook on the run's own thread adds a step while the new stream starts
        deps.plan_tasks["t2"] = {"task_id": "t2", "title": "Another step", "status": "in_progress"}
        update_plan_message(deps)

    hooked = threading.Thread(target=hook)
    hooked.start()
    time.sleep(0.2)
    go.set()
    renewal.join(5)
    hooked.join(5)
    sent_t2 = [c for call in [*deps.client.chat_startStream.call_args_list, *deps.client.chat_appendStream.call_args_list]
               for c in call.kwargs["chunks"] if c.get("id") == "t2"]
    complete_plan_message(deps)
    assert [ts for ts in started if ts not in stopped] == [], f"started {started}, stopped {stopped}"
    assert sent_t2, "the step added during the renewal never reached Slack"
