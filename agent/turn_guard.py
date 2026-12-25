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

An admin's rights (managing anyone's tasks, skills going live unreviewed...) are kept the
same way: a turn that someone else's message has been folded into acts as a non-admin
(coolton is told, and stops to ask the admin for a new message if it needs them), and a
turn that has used them folds in no one else's messages. See admin_rights.

A run that no person asked for and that works from text anyone could have written (the
weekly maintenance run and the maintainer's turns in its thread, kevinton) sets
`no_requester`: it has no admin rights and no personal MCP tools at all.

Other people's words reach a turn in other ways too, and count the same: a system note
about someone else's background job or subagent (agent.steering_store's `owner`), and a
channel watch's matched message, whose wake-up turn starts steered by its author
(run_agent_turn's `steered_by`). Subagent transcripts are guarded like personal tools.

TurnGuard lives on AgentDeps (turn_guard). A subagent's deps are a shallow copy, so the
subagent shares its turn's guard: it is refused the same way, and its use counts.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from pydantic_ai.toolsets import WrapperToolset


@dataclass
class TurnGuard:
    steered_by_other: str = ""         # who else's message was folded in first (a user id)
    used_personal_tools: bool = False  # a personal MCP tool was called this turn
    used_admin_rights: bool = False    # an admin-only check let this turn past (admin_rights)
    personal_call_ids: set = field(default_factory=set)  # those calls' tool_call_ids
    no_requester: str = ""             # why this run acts on untrusted text with no one asking (see above)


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


def standing_task_refusal(deps, what: str) -> str:
    """An error when someone else's message has been folded into this turn, else "". For
    tools that set up `what` (a scheduled task, a trigger...) to run later as a fresh,
    unsteered turn credited to the requester, with their tools and rights: that message
    mustn't be able to leave its instructions there."""
    steered_by = guard_of(deps).steered_by_other
    if not steered_by:
        return ""
    return (f"Error: a message from someone else (<@{steered_by}>) was folded into this turn, so it can't "
            f"create {what}: that would run later as the requester, carrying instructions they may not have "
            "given. Tell the requester to send a new message in this thread, which starts a new turn that can.")


def admin_rights(deps, user_id: str):
    """For a check that lets an admin past (managing someone else's task, say): a callable
    asked only when that check needs it. True when `user_id` is an admin and no one else's
    message has been folded into this turn; a True answer counts as using them."""
    def use() -> bool:
        from agent.admin_alerts import is_admin

        guard = guard_of(deps)
        if guard.steered_by_other or guard.no_requester or not is_admin(user_id):
            return False
        guard.used_admin_rights = True
        return True
    return use


def admin_rights_dropped_note(admin: str, steered_by: str) -> str:
    return (f"[This turn no longer has <@{admin}>'s coolton admin rights: a message from someone else "
            f"(<@{steered_by}>) was folded into it. Carry on as a regular user would; if what's asked "
            f"needs admin rights, stop and tell <@{admin}> to send a new message in this thread, which "
            "starts a new turn that has them.]")


class PersonalToolset(WrapperToolset):
    """One person's own MCP server's tools, guarded per turn (see the module docstring)."""

    async def call_tool(self, name, tool_args, ctx, tool):
        guard = guard_of(ctx.deps)
        if guard.no_requester:
            return (f"Error: {guard.no_requester} works from text other people wrote, so it can't use anyone's "
                    "personal MCP tools.")
        if guard.steered_by_other:
            return refusal(guard.steered_by_other)
        guard.used_personal_tools = True
        if getattr(ctx, "tool_call_id", None):
            guard.personal_call_ids.add(ctx.tool_call_id)
        return await super().call_tool(name, tool_args, ctx, tool)


def kept_from_others(messages: list, deps) -> list:
    """This turn's messages as the thread stores them, for whoever speaks next: the
    sender's custom instructions taken out of their prompt, and their personal MCP
    tools' results replaced with a note."""
    from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

    calls = guard_of(deps).personal_call_ids
    block = getattr(deps, "custom_instructions_block", "")
    who = getattr(deps, "on_behalf_of", "") or getattr(deps, "user_id", "")
    if not calls and not block:
        return messages

    def scrub(content):
        if isinstance(content, str):
            return content.replace(block, "") if block else content
        if isinstance(content, list):
            return [scrub(c) if isinstance(c, str) else c for c in content]
        return content

    out = []
    for message in messages:
        if isinstance(message, ModelRequest):
            parts = []
            for part in message.parts:
                if isinstance(part, UserPromptPart):
                    part = replace(part, content=scrub(part.content))
                elif isinstance(part, ToolReturnPart) and part.tool_call_id in calls:
                    part = replace(part, content=f"[result kept private to <@{who}>: it came from their own account]")
                parts.append(part)
            message = replace(message, parts=parts)
        out.append(message)
    return out
