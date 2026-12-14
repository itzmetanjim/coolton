"""The report a subagent hands back to coolton (agent.subagents.delegate).

Subagents are asked to end with a report under fixed headings (REPORT_FORMAT), Summary
first: older tool results are cut to their first few hundred characters (agent.history_trim)
and observational memory keeps only the start of each, so the Summary is what survives.
A report without a Summary gets one retry (check_report); a weak fallback model that
still doesn't follow the format just hands back what it wrote, never failing the run.

coolton adds its own footer (render): what the subagent actually did, taken from its
messages rather than its word for it (files it wrote in the sandbox, jobs it left
running, how many tool calls), and the id of its stored transcript
(agent.subagent_transcripts). A run that didn't finish (a provider failure, the step
limit, !stop) still hands back what the subagent wrote last plus those facts (salvage),
instead of a one-line error that loses all of its work.
"""
from __future__ import annotations

import re
from typing import Any

from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

SUMMARY_CHARS = 500  # under history_trim.KEEP_CHARS, so the Summary survives trimming

REPORT_FORMAT = f"""## Your reply is a report

End with a report under exactly these headings, in this order (write "None." under one \
with nothing in it):

## Summary
At most {SUMMARY_CHARS} characters: the answer or outcome in plain words, first. If you \
couldn't do it, say so here.

## Findings
Each fact you found, with the exact permalink or URL it came from next to it.

## Changed
Everything you changed: files and sandbox paths written or edited, Slack messages \
posted (with links), anything else created or deleted.

## Still running
Background commands or jobs you started that are still running (with their ids), or None.

## Open questions
What you couldn't find or do, and any assumptions you made."""

_SUMMARY_RE = re.compile(r"^\s{0,3}#{1,4}\s*summary\b", re.IGNORECASE | re.MULTILINE)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,4}\s*\S", re.MULTILINE)
_FINDINGS_RE = re.compile(r"^\s{0,3}#{1,4}\s*findings\b", re.IGNORECASE | re.MULTILINE)

# Tool calls that change a sandbox file, and the argument holding its path.
_FILE_TOOLS = {
    "write_sandbox_file_tool": "path",
    "edit_sandbox_file_tool": "path",
    "upload_file_from_sandbox": "filepath",
}
_LAST_NOTES_CHARS = 6_000


def has_summary(text: str) -> bool:
    return bool(_SUMMARY_RE.search(text or ""))


async def check_report(ctx: RunContext[Any], text: str) -> str:
    """The subagent's final text (an output function, like agent.agent.plain_text_reply).
    Without a Summary heading it's sent back once to be rewritten in the format; after
    that, whatever it writes is accepted."""
    if has_summary(text) or getattr(ctx.deps, "report_retry_used", False):
        return text
    ctx.deps.report_retry_used = True
    raise ModelRetry("Rewrite your final reply as the report, starting with \"## Summary\". "
                     "Don't call any more tools.\n\n" + REPORT_FORMAT)


def _thread_jobs(channel_id: str, thread_ts: str) -> dict[str, str]:
    from agent import background_jobs_store

    try:
        jobs = background_jobs_store.list_jobs()
    except Exception:
        return {}
    return {str(j.get("job_id")): str(j.get("command") or "") for j in jobs
            if j.get("channel_id") == channel_id and j.get("thread_ts") == thread_ts}


def jobs_snapshot(channel_id: str, thread_ts: str) -> set[str]:
    """The ids of this thread's background jobs, before the subagent runs."""
    return set(_thread_jobs(channel_id, thread_ts))


def _call_args(part: ToolCallPart) -> dict:
    try:
        args = part.args_as_dict()
    except Exception:
        return {}
    return args if isinstance(args, dict) else {}


def facts(messages, jobs_before: set[str], channel_id: str, thread_ts: str) -> dict:
    """What the subagent did, read from its messages and the jobs store, not from what it wrote."""
    tool_calls = 0
    files: list[str] = []
    for message in messages or []:
        if not isinstance(message, ModelResponse):
            continue
        for part in message.parts:
            if not isinstance(part, ToolCallPart):
                continue
            tool_calls += 1
            key = _FILE_TOOLS.get(part.tool_name)
            path = _call_args(part).get(key) if key else None
            if isinstance(path, str) and path.strip() and path.strip() not in files:
                files.append(path.strip())
    now = _thread_jobs(channel_id, thread_ts)
    jobs = {job_id: command for job_id, command in now.items() if job_id not in jobs_before}
    return {"tool_calls": tool_calls, "files": files, "jobs": jobs}


def footer(found: dict, transcript_id: str | None) -> str:
    lines = ["## Recorded by coolton", f"- Tool calls: {found.get('tool_calls', 0)}"]
    if found.get("files"):
        lines.append("- Sandbox files written or edited: " + ", ".join(f"`{p}`" for p in found["files"]))
    for job_id, command in (found.get("jobs") or {}).items():
        lines.append(f"- Still running: background job `{job_id}` ({command[:120]})")
    if transcript_id:
        lines.append(f"- Full transcript: `{transcript_id}` (read it with read_subagent_transcript, "
                     "found through search_tools, if you need more detail than this report)")
    return "\n".join(lines)


def _middle_cut(text: str, budget: int) -> str:
    if len(text) <= budget:
        return text
    note = f"\n\n[... {len(text) - budget} characters cut ...]\n\n"
    keep = max(budget - len(note), 0)
    head = keep * 2 // 3
    tail = keep - head
    return text[:head] + note + (text[-tail:] if tail else "")


def _fit(body: str, limit: int) -> str:
    """`body` cut to `limit` characters, keeping its Summary whole: the cut comes out of
    the middle of Findings (or of everything after the Summary, without one)."""
    if len(body) <= limit:
        return body
    summary_match = _SUMMARY_RE.search(body)
    if summary_match:
        next_heading = _HEADING_RE.search(body, summary_match.end())
        split = next_heading.start() if next_heading else len(body)
        head, rest = body[:split], body[split:]
    else:
        head, rest = "", body
    head = head[:min(len(head), limit // 3)]
    budget = limit - len(head)
    findings = _FINDINGS_RE.search(rest)
    if findings:
        end_match = _HEADING_RE.search(rest, findings.end())
        end = end_match.start() if end_match else len(rest)
        section = rest[findings.start():end]
        others = len(rest) - len(section)
        if others < budget:
            return head + rest[:findings.start()] + _middle_cut(section, budget - others) + rest[end:]
    return head + _middle_cut(rest, budget)


def render(report: str, found: dict, transcript_id: str | None, limit: int) -> str:
    """The subagent's report with coolton's footer, at most about `limit` characters."""
    tail = "\n\n" + footer(found, transcript_id)
    return _fit((report or "").strip(), max(limit - len(tail), 1000)) + tail


def last_notes(messages) -> str:
    """The text of the subagent's last response that had any."""
    for message in reversed(messages or []):
        if isinstance(message, ModelResponse):
            text = "\n".join(p.content for p in message.parts if isinstance(p, TextPart) and p.content.strip())
            if text.strip():
                return text.strip()
    return ""


def salvage(messages, reason: str, found: dict, transcript_id: str | None, limit: int) -> str:
    """A report for a run that didn't finish, from what it wrote and did before it stopped."""
    notes = last_notes(messages)
    if len(notes) > _LAST_NOTES_CHARS:
        notes = "[...]\n" + notes[-_LAST_NOTES_CHARS:]
    did = f"it made {found.get('tool_calls', 0)} tool calls"
    if found.get("files"):
        did += f" and wrote {len(found['files'])} sandbox file(s)"
    summary = (f"## Summary\nThe subagent didn't finish: {reason}. Before that {did}. Its last notes "
               "are below; check the transcript before relying on them, and don't assume the "
               "task is done.")
    body = summary + "\n\n## Last notes from the subagent\n" + (notes or "None: it hadn't written anything yet.")
    return render(body, found, transcript_id, limit)
