"""`!help`, `!connections`, `!rfc`, `!usage`, `!status` and the thread pin commands (`!pin`,
`!pins`, `!unpin`, agent.thread_pins): chat commands answered ephemerally, like `!stop`,
without starting a turn."""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

COMMANDS = ("!help", "!connections", "!rfc", "!usage", "!status")


def _command_body(text: str, bot_id: str) -> str:
    """`text` without a leading @mention of the bot or an admin's [!DONTFLAGTHIS] marker
    (listeners.events.shared), in either order, so a command still parses with them."""
    from listeners.events.shared import strip_dont_flag

    stripped = strip_dont_flag(text or "")
    mention = f"<@{bot_id}>" if bot_id else ""
    if mention and stripped.startswith(mention):
        stripped = strip_dont_flag(stripped[len(mention):])
    return stripped


def parse_command(text: str, bot_id: str = "") -> str | None:
    """The command if `text` is exactly one (optionally after an @mention of
    the bot), else None — a message merely mentioning "!help" isn't one."""
    stripped = _command_body(text, bot_id)
    if stripped in COMMANDS:
        return stripped
    from agent.thread_pins import parse as parse_pin_command

    return parse_pin_command(stripped)


def parse_btw(text: str, bot_id: str = "") -> str | None:
    """The question in a `!btw <question>` (optionally after an @mention of the bot), ""
    for a bare `!btw`, else None. Answered by agent.btw, never as steering."""
    stripped = _command_body(text, bot_id)
    match = re.match(r"!btw(?:\s+(.*))?$", stripped, re.IGNORECASE | re.DOTALL)
    return (match.group(1) or "").strip() if match else None


_HANDOFF = re.compile(r"^!(handoff|fork)(?:\s+(.*))?$", re.DOTALL)
_TARGET = re.compile(r"^(?:<#([CG][A-Z0-9]+)(?:\|[^>]*)?>|(dm))(?=\s|$)\s*(.*)$", re.DOTALL | re.IGNORECASE)


def parse_handoff(text: str, bot_id: str = "") -> tuple[str, str | None, str] | None:
    """`!handoff [goal]` / `!fork [#channel | dm] [goal]` (optionally after an @mention of
    the bot) as (kind, target, goal): target is a channel id, "dm", or None for a new
    thread in the same channel (agent.handoff). None if `text` isn't one."""
    stripped = _command_body(text, bot_id)
    match = _HANDOFF.match(stripped)
    if not match:
        return None
    kind, rest = match.group(1), (match.group(2) or "").strip()
    target_match = _TARGET.match(rest)
    if not target_match:
        return kind, None, rest
    channel, dm, goal = target_match.groups()
    return kind, channel or ("dm" if dm else None), goal.strip()


def help_text() -> str:
    return "\n".join([
        "*hey, i'm coolton.* mention me in a thread or DM me with anything: questions, code, research, "
        "files, or a hand with a task.",
        "",
        "*commands*",
        "• `!help`: this list",
        "• `!stop`: stop everything i'm running in this thread",
        "• `!status`: what i have going in this thread (a reply, background work, waits, "
        "schedules, triggers), without interrupting it",
        "• `!btw <question>`: a quick side question about the thread, answered only to you, "
        "without interrupting what i'm doing",
        "• `!connections`: your MCP servers and model endpoints, with their status",
        "• `!usage`: how much of today's model and sandbox budget you've used",
        "• `!handoff [goal]`: carry this thread on in a new one, from a brief you check first (its sandbox "
        "moves along)",
        "• `!fork [#channel | dm] [goal]`: the same, but this thread stays as it is; the new thread can be "
        "in a public channel you're in, or our DM",
        "• `!rfc`: the RFC 2i agent rule tags i found in this channel's topic and description, "
        "and what they stop me doing",
        "• `!pin <text>`: pin something i'll keep in mind every turn in this thread (or react "
        ":pushpin: to your message); `!pins` lists them, `!unpin <n>` removes one",
        "• in the thread of a huddle i'm in: `!kick-coolton` makes me leave, `!no-notes` means i won't "
        "post notes from the call when i leave",
        "",
        "*in a message*",
        "• `[!WITH:tag]`: force a class of model for that turn, e.g. `[!WITH:vision]`",
        "• `[!DEBUG]`: after the reply, get a breakdown of where the time went",
        "• `[!FAST]`: answer quickly instead of researching carefully",
        "• `[!FLAGTHIS]`: try coolton's \"are you a person\" check on yourself",
        "• `[!DONTFLAGTHIS]` (admins only): skip that check for this message, for testing coolton",
        "• start a message with `##`, `;;` or `aside ##` and i'll ignore it",
        "",
        "*on any message* (its ⋮ menu)",
        "• *Ask coolton about this*: ask about it, answered in your DM or in its thread",
        "• *Explain with coolton* / *Translate with coolton*: answered privately in your DM",
        "",
        "custom instructions, your own models (BYOK) and MCP servers are in my *Home* tab.",
        *_guide_line(),
    ])


def _guide_line() -> list[str]:
    """A link to the feature guide canvas (agent.feature_guide_canvas), once it exists."""
    try:
        from agent.feature_guide_canvas import canvas_url

        url = canvas_url()
    except Exception:
        logger.exception("!help: couldn't read the feature guide canvas link")
        url = ""
    return [f"everything i can do, with examples: <{url}|the coolton guide>"] if url else []


def connections_text(user_id: str) -> str:
    lines = ["*your connections*"]

    try:
        from agent.mcp_health import get_cached_health

        health = get_cached_health()
        if health.get("healthy") is True:
            lines.append("• Slack MCP server: connected")
        elif health.get("healthy") is False:
            lines.append(f"• Slack MCP server: down ({health.get('last_detail') or 'unknown error'})")
        else:
            lines.append("• Slack MCP server: not checked yet")
    except Exception:
        logger.exception("!connections: couldn't read Slack MCP health")
        lines.append("• Slack MCP server: couldn't check right now")

    lines.append("• Context7 (library docs): built in")

    try:
        from agent.mcp_server_store import get_user_servers

        servers = get_user_servers(user_id)
        if servers:
            lines += [f"• MCP server *{s['name']}*: {s['url']}" for s in servers]
        else:
            lines.append("• your MCP servers: none yet")
    except Exception:
        logger.exception("!connections: couldn't list MCP servers for %s", user_id)
        lines.append("• your MCP servers: couldn't read them right now")

    try:
        from agent.byok_store import get_image_endpoint_id, get_text_endpoint_id, get_user_endpoints

        endpoints = get_user_endpoints(user_id)
        text_id, image_id = get_text_endpoint_id(user_id), get_image_endpoint_id(user_id)
        for ep in endpoints:
            uses = [use for use, active in (("text", ep["id"] == text_id), ("images", ep["id"] == image_id)) if active]
            used = f", used for {' and '.join(uses)}" if uses else ", not in use"
            lines.append(f"• your model *{ep['name']}*: `{ep['model']}`{used}")
        if not endpoints:
            lines.append("• your own models (BYOK): none")
    except Exception:
        logger.exception("!connections: couldn't list BYOK endpoints for %s", user_id)
        lines.append("• your own models (BYOK): couldn't read them right now")

    lines += ["", "manage these from my *Home* tab."]
    return "\n".join(lines)


def status_text(channel_id: str, thread_ts: str | None, user_id: str) -> str:
    """`!status`: what coolton has going in the thread (agent.thread_activity), then the
    asker's own budget. thread_ts None covers a whole DM."""
    from agent.thread_activity import render, snapshot

    text = render(snapshot(channel_id, thread_ts, user_id))
    try:
        from agent.usage_budget import summary_text

        text += "\n\n" + summary_text(user_id)
    except Exception:
        logger.exception("!status: couldn't read %s's usage", user_id)
    return text


def respond(client, command: str, channel_id: str, user_id: str, thread_ts: str | None) -> None:
    """Post `command`'s answer ephemerally in thread_ts (None: a DM's top level, which
    `!status` covers whole)."""
    from agent import thread_pins

    if command.split(maxsplit=1)[0] in thread_pins.COMMANDS:
        thread_pins.respond(client, command, channel_id, user_id, thread_ts)
        return
    if command == "!status":
        text = status_text(channel_id, thread_ts, user_id)
    elif command == "!rfc":
        from agent.rfc_tags import report

        text = report(channel_id)
    elif command == "!usage":
        from agent.usage_budget import summary_text

        text = summary_text(user_id)
    else:
        text = help_text() if command == "!help" else connections_text(user_id)
    try:
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=text, thread_ts=thread_ts or None)
    except Exception:
        logger.exception("Failed to post %s reply", command)
