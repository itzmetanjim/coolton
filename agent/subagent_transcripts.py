"""Subagent transcripts, kept so coolton can look past a subagent's report when it needs to.

agent.subagents.delegate saves every run's messages here under a short id (its report's
footer names it) and read_subagent_transcript opens it. An id only opens in the thread
whose turn ran the subagent: the file is keyed by channel and thread too, so a transcript
never leaks into another conversation. Within that thread it opens only for the person
whose request ran it: a transcript holds every raw tool result (from their own MCP
servers, say), where the thread's history only kept the report. What's stored is a
rendered transcript (the task, the subagent's text, its tool calls and clipped results),
run through agent.redact first: tool results are already redacted, but tool-call
arguments and model text aren't. That redaction doesn't alert the admins: nothing is
posted, and the secret was already reported if it came from a tool result. A transcript
is forgotten TTL_SECONDS after it was written.
"""
from __future__ import annotations

import logging
import os
import re
import time
import uuid
from urllib.parse import quote

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

DIRECTORY = "subagent_transcripts"
TTL_SECONDS = 14 * 24 * 60 * 60
PAGE_CHARS = 20_000
_TEXT_CHARS = 8_000
_ARGS_CHARS = 2_000
_RESULT_CHARS = 4_000
_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")


def _path(channel_id: str, thread_ts: str, transcript_id: str) -> str:
    return os.path.join(DIRECTORY, quote(f"{channel_id}:{thread_ts}~{transcript_id}", safe="") + ".json")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f" [... {len(text) - limit} more characters]"


def _content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(i if isinstance(i, str) else "[image]" for i in content)
    return str(content)


def render(messages) -> str:
    """The messages as readable transcript lines."""
    lines = []
    for message in messages or []:
        if isinstance(message, ModelResponse):
            for part in message.parts:
                if isinstance(part, TextPart) and part.content.strip():
                    lines.append(f"[subagent] {_clip(part.content.strip(), _TEXT_CHARS)}")
                elif isinstance(part, ToolCallPart):
                    args = part.args if isinstance(part.args, str) else str(part.args)
                    lines.append(f"[tool call] {part.tool_name}({_clip(args, _ARGS_CHARS)})")
        elif isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart):
                    lines.append(f"[task] {_clip(_content(part.content).strip(), _TEXT_CHARS)}")
                elif isinstance(part, ToolReturnPart):
                    lines.append(f"[result of {part.tool_name}] {_clip(_content(part.content), _RESULT_CHARS)}")
    return "\n\n".join(lines)


def requester_of(deps) -> str:
    """The person a run acts for (an automated wake-up's user_id is synthetic)."""
    return getattr(deps, "on_behalf_of", "") or getattr(deps, "user_id", "") or ""


def save(channel_id: str, thread_ts: str, target: str, task: str, messages, outcome: str,
         requester: str = "") -> str | None:
    """Store a subagent run's transcript; returns its id, or None if there was nothing to
    store or it couldn't be saved."""
    from agent.redact import redact

    text = render(messages)
    if not text:
        return None
    transcript_id = uuid.uuid4().hex[:10]
    try:
        _forget_expired()
        save_json(_path(channel_id, thread_ts, transcript_id), {
            "target": target,
            "task": redact(task[:500], context="subagent transcript", notify=False),
            "outcome": outcome,
            "requester": requester,
            "timestamp": time.time(),
            "transcript": redact(text, context="subagent transcript", notify=False),
        }, private=True, indent=None)
    except Exception:
        logger.exception("Couldn't save a subagent transcript")
        return None
    return transcript_id


def read(channel_id: str, thread_ts: str, transcript_id: str, offset: int = 0, requester: str = "") -> str:
    """A page of a transcript saved in this thread for `requester`, or why it can't be read."""
    transcript_id = (transcript_id or "").strip().strip("`")
    if not _ID_RE.match(transcript_id):
        return "Error: that isn't a subagent transcript id (it's in the `Full transcript` line of a subagent's report)."
    path = _path(channel_id, thread_ts, transcript_id)
    entry = load_json(path, default=lambda: None)
    written_at = entry.get("timestamp") if isinstance(entry, dict) else None
    if not isinstance(written_at, (int, float)) or time.time() - written_at > TTL_SECONDS:
        return (f"Error: no subagent transcript `{transcript_id}` in this thread. Transcripts open only "
                "in the thread whose subagent made them, and are kept for 14 days.")
    if (entry.get("requester") or "") != (requester or ""):
        return (f"Error: subagent transcript `{transcript_id}` was made for another person's request, so "
                "it opens only for them. Rely on the subagent's report in this thread instead.")
    text = str(entry.get("transcript") or "")
    offset = max(int(offset or 0), 0)
    if offset >= len(text):
        return f"(End of transcript: it's {len(text)} characters long.)"
    page = text[offset:offset + PAGE_CHARS]
    header = (f"Subagent transcript `{transcript_id}` ({entry.get('target')}, {entry.get('outcome')}), "
              f"characters {offset}-{offset + len(page)} of {len(text)}.")
    more = offset + len(page) < len(text)
    footer = f"\n\n[More: call again with offset={offset + len(page)}.]" if more else ""
    return f"{header}\n\n{page}{footer}"


def _forget_expired() -> None:
    cutoff = time.time() - TTL_SECONDS
    try:
        files = list(os.scandir(DIRECTORY))
    except FileNotFoundError:
        return
    for f in files:
        try:
            if f.name.endswith(".json") and f.stat().st_mtime < cutoff:
                os.remove(f.path)
        except OSError:
            pass
