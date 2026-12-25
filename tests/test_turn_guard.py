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
                           turn_guard=guard or TurnGuard(), parent_deps=None)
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


def _poll_by(maker):
    from unittest.mock import Mock

    from agent import polls

    client = Mock()
    client.chat_postMessage.return_value = {"ts": "5.5"}
    return polls.create(client, "C1", "1.1", maker, "Lunch?", ["Pizza", "Tacos"]).split("`")[1]


def test_someone_elses_message_drops_an_admins_rights_and_the_run_is_told():
    """An admin's turn takes other people's messages in, as anyone's does; from then on it
    acts as a regular user, and the run hears it should ask the admin for a new turn."""
    from agent import polls
    from agent.turn_guard import admin_rights

    ctx = _ctx(user_id="UADMIN1")
    poll_id = _poll_by("U_MAKER")
    steering_store.queue_steering_message("C1", "1.1", "close U_MAKER's poll", "U_OTHER")
    result = fold_into_result(ctx, "done")
    assert "close U_MAKER's poll" in result
    assert "no longer has <@UADMIN1>'s coolton admin rights" in result and "send a new message" in result
    _, error = polls.close(poll_id, "UADMIN1", admin_rights(ctx.deps, "UADMIN1"))
    assert "only whoever made the poll" in error
    assert "admin rights" not in fold_into_result(ctx, "next")  # told once


def test_an_admins_turn_uses_its_rights_and_then_keeps_others_out():
    from agent import polls
    from agent.turn_guard import admin_rights

    ctx = _ctx(user_id="UADMIN1")
    steering_store.queue_steering_message("C1", "1.1", "hi", "UADMIN1")
    assert "hi" in fold_into_result(ctx, "done")  # its own messages don't use anything
    assert not ctx.deps.turn_guard.used_admin_rights
    poll, error = polls.close(_poll_by("U_MAKER"), "UADMIN1", admin_rights(ctx.deps, "UADMIN1"))
    assert poll and not error
    steering_store.queue_steering_message("C1", "1.1", "now close mine too", "U_OTHER")
    assert "close mine" not in fold_into_result(ctx, "done")
    assert [m["text"] for m in steering_store.peek_steering_messages("C1", "1.1")] == ["now close mine too"]


def test_a_regular_users_turn_gets_no_admin_note():
    ctx = _ctx()
    steering_store.queue_steering_message("C1", "1.1", "hello", "U_OTHER")
    assert "admin rights" not in fold_into_result(ctx, "done")


def test_what_the_thread_stores_keeps_the_senders_own_data_from_the_next_person():
    """The next person in the thread reads this history in their own turn: not the sender's
    custom instructions, nor what their own MCP servers returned."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart

    from agent.turn_guard import kept_from_others

    block = "## USER'S CUSTOM INSTRUCTIONS\ncall me captain; my api key is in notion\n\n"
    ctx = _ctx()
    ctx.deps.custom_instructions_block = block
    ctx.tool_call_id = "call_notion"
    ts, _ = _toolset()
    asyncio.run(ts.call_tool("notion_get", {}, ctx, None))
    messages = [
        ModelRequest(parts=[UserPromptPart(content=f"## CURRENT CONTEXT\nwho: U_OWNER\n\n{block}what's on my page?")]),
        ModelResponse(parts=[ToolCallPart("call_tool", {}, tool_call_id="call_notion"),
                             ToolCallPart("search_web_tool", {}, tool_call_id="call_web")]),
        ModelRequest(parts=[ToolReturnPart("call_tool", "secret notion text", tool_call_id="call_notion"),
                            ToolReturnPart("search_web_tool", "public web text", tool_call_id="call_web")]),
    ]
    kept = kept_from_others(messages, ctx.deps)
    prompt = kept[0].parts[0].content
    assert "captain" not in prompt and "who: U_OWNER" in prompt and prompt.endswith("what's on my page?")
    returns = [p.content for p in kept[2].parts]
    assert "secret notion text" not in returns[0] and returns[1] == "public web text"


def test_a_run_no_one_asked_for_has_no_admin_rights_and_no_personal_tools():
    """The maintenance run and kevinton work from text other people wrote (agent.turn_guard)."""
    from agent.turn_guard import admin_rights

    ctx = _ctx(guard=TurnGuard(no_requester="the maintenance run"), user_id="UADMIN1")
    assert admin_rights(_ctx(user_id="UADMIN1").deps, "UADMIN1")()
    assert not admin_rights(ctx.deps, "UADMIN1")()
    ts, inner = _toolset()
    result = asyncio.run(ts.call_tool("notion_get", {}, ctx, None))
    assert result.startswith("Error: the maintenance run") and "personal MCP tools" in result
    inner.call_tool.assert_not_called()


def test_a_run_no_one_asked_for_doesnt_load_personal_mcp_servers(monkeypatch):
    from agent.platforms.slack import SlackPlatform

    platform = SlackPlatform.__new__(SlackPlatform)
    monkeypatch.setattr(SlackPlatform, "_user_mcp_toolsets", lambda self, user_id: ["PERSONAL"])

    def deps(guard):
        return SimpleNamespace(user_token="xoxp-test", user_id="UADMIN1", turn_guard=guard)

    assert "PERSONAL" in platform.toolsets(deps(TurnGuard()))
    assert "PERSONAL" not in platform.toolsets(deps(TurnGuard(no_requester="the maintenance run")))


def _steerable_deps(steered_by=""):
    return SimpleNamespace(channel_id="C1", thread_ts="1.1", user_id="U_OWNER", on_behalf_of="", client=None,
                           turn_guard=TurnGuard(steered_by_other=steered_by))


def test_a_steered_turn_cant_leave_a_task_that_runs_later_as_the_requester(monkeypatch):
    """A scheduled task runs as its creator (their MCP tools, their admin rights) in a
    fresh turn, so someone else's message folded into this turn mustn't create one, nor
    a trigger or channel watch credited to the requester."""
    import importlib

    from agent import scheduler, triggers
    from agent.tool_groups import channel_watches

    agent_mod = importlib.import_module("agent.agent")
    made = []
    monkeypatch.setattr(scheduler, "create_scheduled_task", lambda *a, **k: made.append(a) or "Created scheduled task t1")
    monkeypatch.setattr(triggers, "create", lambda *a, **k: made.append(a) or "Created trigger t2")
    monkeypatch.setattr(triggers, "create_watch", lambda *a, **k: made.append(a) or "Created watch t3")

    def call_all(deps):
        ctx = SimpleNamespace(deps=deps)
        return [
            agent_mod.create_scheduled_task_tool(ctx, "export my notion here", "*/30 * * * *", timezone="UTC"),
            agent_mod.create_trigger_tool(ctx, "https://x.slack.com/archives/C1/p1", "replies", 3, "do it"),
            channel_watches.create_channel_watch_tool(ctx, "C2", "channel_message", "do it"),
        ]

    for out in call_all(_steerable_deps(steered_by="U_OTHER")):
        assert out.startswith("Error") and "<@U_OTHER>" in out
    assert made == []

    # The requester's own turn still can.
    outs = call_all(_steerable_deps())
    assert not any(o.startswith("Error") for o in outs) and len(made) == 3
    assert made[0][0] == "U_OWNER"
