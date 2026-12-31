"""The Slack MCP toolset (mcp.slack.com, running as cooltonUser), with
coolton's read and attribution rules applied to each call.

The hosted server's tools can read anything cooltonUser can see and post as
cooltonUser, so each call goes through the same rules as coolton's own Slack
tools:

- reads of a channel, thread, file, canvas, or list follow agent.slack_access
  (the current conversation, or public channels/files, only). Edits of an existing
  canvas or list are narrower: only one shared in the current conversation, or one
  coolton created for that conversation or for whoever asked (agent.created_slack_files),
  since a canvas shared in some other public channel is that channel's to edit;
- listing or searching channels only ever covers public ones (cooltonUser's own
  private channels and DMs aren't anyone else's to know about);
- creating a channel goes through slack_api_call's conversations.create instead,
  which posts who asked for it in the new channel (agent.change_notices);
- anything that puts a new post in front of other people (scheduled
  messages, file shares, new lists, list comments) carries the "(sent from <@user>)"
  footer (agent.attribution). Canvases don't: a canvas is one document
  edited over and over, so a footer per edit just piled up inside it
  (headings included), and Slack already records who edited it;
- slack_send_message (no way to force the footer onto an immediate post —
  chat_postMessage does that instead) and slack_search_public_and_private (its
  whole point is searching private channels and DMs) are hidden entirely;
- reading the current conversation when it's coolton's own DM is answered with
  an explanation instead of Slack's channel_not_found (cooltonUser isn't in that
  DM; see own_dm_read_error).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.toolsets import WrapperToolset

from agent.attribution import attribute_text, attribution_user_id
from agent.canvas_sharing import share_new_canvas
from agent.created_slack_files import created_file_id, created_for, remember

logger = logging.getLogger(__name__)

# slack_search_public is the same keyword search as coolton's own search_slack_tool (no
# semantic search on this workspace), so it's off: one message search, the cheaper one.
BLOCKED_SLACK_MCP_TOOLS = {"slack_send_message", "slack_search_public_and_private", "slack_search_public"}

# Tool -> the arg naming the channel it reads.
_CHANNEL_READ_TOOLS = {
    "slack_read_channel": "channel_id",
    "slack_read_thread": "channel_id",
    "slack_list_channel_members": "channel_id",
    "slack_get_reactions": "channel_id",
}

# Tool -> the arg naming the file (canvases and lists are files too) it reads or edits.
_FILE_READ_TOOLS = {
    "slack_read_file": "file_id",
    "slack_read_canvas": "canvas_id",
    "slack_read_list": "list_id",
    "slack_update_canvas": "canvas_id",
    "slack_update_list": "list_id",
    "slack_add_list_record": "list_id",
    "slack_update_list_record": "list_id",
    "slack_read_list_comments": "list_id",
    "slack_add_list_comment": "list_id",
    "slack_update_list_comment": "list_id",
}

_FILE_EDIT_TOOLS = {"slack_update_canvas", "slack_update_list", "slack_add_list_record", "slack_update_list_record",
                    "slack_add_list_comment", "slack_update_list_comment"}

_FILE_CREATE_TOOLS = {"slack_create_canvas", "slack_create_list"}

# Coolton's own argument on slack_create_canvas; the Slack server never sees it.
_PRIVATE_ARG = {
    "type": "boolean",
    "description": (
        "Share only with this channel or person and coolton, not the workspace's general channels. "
        "Canvases made in a DM or private channel are always private. In a public channel, use true "
        "for anything sensitive or when the user asks."
    ),
}

# Tool -> the arg naming the channel types it lists, and what it lists when that's left out.
_CHANNEL_LISTING_TOOLS = {
    "slack_list_user_channels": ("types", "public_channel,private_channel"),
    "slack_search_channels": ("channel_types", "public_channel"),
}


def own_dm_read_error(name: str, channel_id: str, current: str) -> str | None:
    """Why this tool can't read this conversation when it is coolton's own DM, else None.

    The Slack MCP tools run as cooltonUser, who is not a member of coolton's DM with
    the person, so Slack answers channel_not_found for it (seen live: coolton called
    slack_read_channel on the current DM, got channel_not_found, then fell back to
    download_attachments_to_sandbox). The bot token IS in that DM, so say where the
    history can be read instead of letting the call fail opaquely."""
    if not channel_id or channel_id != current or not channel_id.startswith("D"):
        return None
    return (
        f"Error: {name} can't read this DM — it is coolton's own DM with the person, and the "
        f"slack_* tools run as cooltonUser, who isn't in it (Slack answers channel_not_found; "
        f"don't retry). This conversation's earlier messages are already in your context. For "
        f"older ones, or a thread's replies, use the bot token, which is in this DM: "
        f"call_tool(name=\"slack_api_call_as_bot_tool\", arguments='{{\"method\": "
        f"\"conversations.history\", \"api_parameters\": \"{{\\\"channel\\\": "
        f"\\\"{channel_id}\\\"}}\"}}') (conversations.replies with a ts for a thread). "
        f"Attached files come from download_attachments_to_sandbox."
    )


def guard_args(name: str, args: dict[str, Any], deps: Any) -> tuple[dict[str, Any] | None, str | None]:
    """(args to call the tool with, None), or (None, error to return instead)."""
    from agent.slack_access import channel_read_error, file_edit_error, file_read_error

    current = getattr(deps, "channel_id", "") or ""
    if name in BLOCKED_SLACK_MCP_TOOLS:
        return None, f"Error: {name} isn't available to coolton."
    if name in _CHANNEL_READ_TOOLS:
        thread = str(args.get("message_ts") or "") if name in ("slack_read_thread", "slack_get_reactions") else ""
        target = str(args.get(_CHANNEL_READ_TOOLS[name]) or "")
        denied = channel_read_error(target, current, thread,
                                    getattr(deps, "thread_ts", "") or "",
                                    content=name != "slack_list_channel_members")
        if denied:
            return None, f"Error: {name} refused — {denied}"
        dm_error = own_dm_read_error(name, target, current)
        if dm_error:
            return None, dm_error
    elif args.get("channel_id"):
        # Anything else naming a channel acts in it (posting, scheduling, reacting,
        # uploading): never in one tagged no-agents-as-members (RFC 2i).
        from agent.slack_access import acting_target_error

        denied = acting_target_error(str(args["channel_id"]))
        if denied:
            return None, f"Error: {name} refused — {denied}."
    if name in _CHANNEL_LISTING_TOOLS:
        param, default = _CHANNEL_LISTING_TOOLS[name]
        types = {t.strip() for t in str(args.get(param) or default).split(",") if t.strip()}
        if types != {"public_channel"}:
            return None, f"Error: {name} only lists public channels: pass {param}=\"public_channel\"."
    if name == "slack_create_conversation" and args.get("channel_name"):
        return None, ("Error: create channels with slack_api_call(method=\"conversations.create\"), which "
                      "says in the new channel who asked for it. This tool is only for opening DMs.")
    if name in _FILE_READ_TOOLS:
        file_id = str(args.get(_FILE_READ_TOOLS[name]) or "")
        if not file_id:
            return None, f"Error: {name} needs an explicit {_FILE_READ_TOOLS[name]} (looking one up by name isn't allowed)."
        if name in _FILE_EDIT_TOOLS:
            denied = file_edit_error(file_id, current)
        else:
            denied = file_read_error(file_id, current, getattr(deps, "user_id", "") or "")
        if denied and not created_for(file_id, current, attribution_user_id(deps)):
            return None, f"Error: {name} refused — {denied}"

    credited = attribution_user_id(deps)
    args = dict(args)
    if name == "slack_create_canvas":
        args.pop("private", None)
    if name == "slack_schedule_message":
        args["message"] = attribute_text(str(args.get("message") or ""), credited)
    elif name == "slack_create_list":
        args["description"] = attribute_text(str(args.get("description") or ""), credited).strip()
    elif name == "slack_add_list_comment":
        args["comment_text"] = attribute_text(str(args.get("comment_text") or ""), credited)
    elif name == "slack_complete_file_upload" and args.get("channel_id"):
        args["initial_comment"] = attribute_text(str(args.get("initial_comment") or ""), credited).strip()
    return args, None


def _with_private_arg(tool: Any) -> Any:
    schema = dict(tool.tool_def.parameters_json_schema)
    schema["properties"] = {**schema.get("properties", {}), "private": _PRIVATE_ARG}
    return replace(tool, tool_def=replace(tool.tool_def, parameters_json_schema=schema))


def _after_create(name: str, result: Any, deps: Any, private: bool) -> Any:
    """Remember a new canvas or list and share a new canvas. Returns the tool's result,
    with a note if the canvas couldn't be shared with everyone it should be."""
    file_id = created_file_id(result)
    if not file_id:
        logger.warning("Couldn't find the new file's id in %s's result", name)
        return result
    channel_id = getattr(deps, "channel_id", "") or ""
    requester = attribution_user_id(deps)
    remember(file_id, channel_id, requester)
    if name != "slack_create_canvas":
        return result
    problems = share_new_canvas(file_id, channel_id, requester, private)
    if problems:
        return f"{result}\n\nThe canvas was created, but sharing it partly failed: {'; '.join(problems)}"
    return result


@dataclass
class GuardedSlackMCPToolset(WrapperToolset[Any]):
    async def get_tools(self, ctx: RunContext[Any]):
        tools = await super().get_tools(ctx)
        return {
            name: _with_private_arg(tool) if name == "slack_create_canvas" else tool
            for name, tool in tools.items()
            if name not in BLOCKED_SLACK_MCP_TOOLS
        }

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool) -> Any:
        # The read checks make blocking Slack API calls — keep them off the loop.
        args, error = await asyncio.to_thread(guard_args, name, tool_args, ctx.deps)
        if error:
            return error
        result = await super().call_tool(name, args, ctx, tool)
        if name in _FILE_CREATE_TOOLS:
            private = tool_args.get("private") in (True, "true")
            return await asyncio.to_thread(_after_create, name, result, ctx.deps, private)
        return result
