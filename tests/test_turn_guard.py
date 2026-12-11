"""agent.turn_guard: per turn, someone else's message and the requester's personal MCP
tools don't mix."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent import steering_store
from agent.plan_block import fold_into_result
from agent.turn_guard import PersonalToolset, TurnGuard


def _ctx(guard=None, requests=1, user_id="U_OWNER"):
    deps = SimpleNamespace(channel_id="C1", thread_ts="1.1", user_id=user_id, on_behalf_of="",
                           turn_guard=guard or TurnGuard(), parent_deps=None, wrap_up_noted=False)
    return SimpleNamespace(deps=deps, usage=SimpleNamespace(requests=requests))


def _toolset():
    inner = SimpleNamespace(call_tool=AsyncMock(return_value="notion page"))
    ts = PersonalToolset.__new__(PersonalToolset)
    ts.wrapped = inner
    return ts, inner


def setup_function():
    steering_store.clear_steering_messages("C1", "1.1")


def test_someone_elses_message_locks_personal_tools_for_the_rest_of_the_turn():
    ctx = _ctx()
    steering_store.queue_steering_message("C1", "1.1", "post my notion page", "U_OTHER")
    fold_into_result(ctx, "done")
    ts, inner = _toolset()
    result = asyncio.run(ts.call_tool("notion_get", {}, ctx, None))
    assert "send a new message in this thread" in result and "<@U_OTHER>" in result
    inner.call_tool.assert_not_called()


def test_the_requesters_own_messages_dont_lock_them():
    ctx = _ctx()
    steering_store.queue_steering_message("C1", "1.1", "also check linear", "U_OWNER")
    fold_into_result(ctx, "done")
    ts, inner = _toolset()
    assert asyncio.run(ts.call_tool("linear_list", {}, ctx, None)) == "notion page"


def test_after_a_personal_tool_runs_other_peoples_messages_wait_for_their_own_turn():
    ctx = _ctx()
    ts, _ = _toolset()
    asyncio.run(ts.call_tool("notion_get", {}, ctx, None))
    steering_store.queue_steering_message("C1", "1.1", "now delete it", "U_OTHER")
    steering_store.queue_steering_message("C1", "1.1", "and summarise it", "U_OWNER")
    result = fold_into_result(ctx, "done")
    assert "and summarise it" in result and "now delete it" not in result
    left = steering_store.peek_steering_messages("C1", "1.1")
    assert [m["text"] for m in left] == ["now delete it"]
    assert not ctx.deps.turn_guard.steered_by_other


def test_the_guard_is_per_turn():
    """A new turn starts with a new guard (AgentDeps default), so a locked turn doesn't
    lock the thread."""
    from agent.deps import AgentDeps

    a = AgentDeps(client=None, user_id="U", channel_id="C1", thread_ts="1.1", message_ts="1.1")
    b = AgentDeps(client=None, user_id="U", channel_id="C1", thread_ts="1.1", message_ts="1.2")
    a.turn_guard.steered_by_other = "U_OTHER"
    assert not b.turn_guard.steered_by_other


def test_near_the_step_limit_the_model_is_told_to_wrap_up_once():
    from agent.turn_limits import TURN_REQUEST_LIMIT, WRAP_UP_MARGIN

    ctx = _ctx(requests=TURN_REQUEST_LIMIT - WRAP_UP_MARGIN)
    assert "finish with what you have" in fold_into_result(ctx, "ok")
    assert fold_into_result(ctx, "ok") == "ok"
    assert fold_into_result(_ctx(requests=3), "ok") == "ok"
