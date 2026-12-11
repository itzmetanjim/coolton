"""Keeping someone's personal MCP tools out of reach of other people, per turn.

People connect their own MCP servers (Notion, Linear...) in App Home
(agent.mcp_server_store), and coolton loads their tools into every turn that person
starts, public threads included. Anyone else in a thread can send a message into that
turn while it runs (agent.steering_store), which coolton folds into it: a prompt-level
label ("a DIFFERENT person") was all that kept that message from using the requester's
accounts. Now, per turn (not per thread):

- a turn that someone else's message has been folded into can't call a personal MCP
  tool: the call answers with an error saying to start a new turn in the thread;
- a turn that has called a personal MCP tool folds in no one else's messages: they stay
  queued and get their own turn once this one ends (listeners.events.turn).

TurnGuard lives on AgentDeps (turn_guard). A subagent's deps are a shallow copy, so the
subagent shares its turn's guard: it is refused the same way, and its use counts.
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_ai.toolsets import WrapperToolset


@dataclass
class TurnGuard:
    steered_by_other: str = ""         # who else's message was folded in first (a user id)
    used_personal_tools: bool = False  # a personal MCP tool was called this turn


def guard_of(deps) -> TurnGuard:
    guard = getattr(deps, "turn_guard", None)
    if guard is None:
        guard = TurnGuard()
        try:
            deps.turn_guard = guard
        except Exception:
            pass
    return guard


def refusal(steered_by: str) -> str:
    return (f"Error: this turn can't use the requester's personal MCP tools (from servers they connected "
            f"in coolton's App Home): a message from someone else (<@{steered_by}>) was folded into this "
            "turn, and it could have steered what gets done with their account. Tell the requester to send "
            "a new message in this thread, which starts a new turn that can use them.")


class PersonalToolset(WrapperToolset):
    """One person's own MCP server's tools, guarded per turn (see the module docstring)."""

    async def call_tool(self, name, tool_args, ctx, tool):
        guard = guard_of(ctx.deps)
        if guard.steered_by_other:
            return refusal(guard.steered_by_other)
        guard.used_personal_tools = True
        return await super().call_tool(name, tool_args, ctx, tool)
