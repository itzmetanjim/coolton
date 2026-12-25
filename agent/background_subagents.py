"""Subagents that run in the background, past the end of the turn that started them.

delegate_to_subagent(s) block the turn until the subagent is done, so a long piece of
work (a deep research question, a big refactor in the sandbox) kept the person waiting
with nothing to say. start_background_subagent starts the same subagent
(agent.subagents.delegate) on its own thread and returns at once; the turn can answer
and end. When the subagent finishes, its result reaches coolton the way a finished
background job's output does (agent.background_jobs_poller): folded into the running
turn as a system note if there is one, otherwise a new turn in the thread, credited to
whoever started it.

At most MAX_PER_THREAD at a time per thread. They live only in memory, so a restart of
coolton loses one still running without a word; the tool says so, for work that matters.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

MAX_PER_THREAD = 3
_executor = ThreadPoolExecutor(max_workers=12, thread_name_prefix="bg-subagent")
_lock = threading.Lock()
_running: dict[str, dict] = {}  # id -> {"channel_id", "thread_ts", "target", "task", "owner", "started_at"}


def running_in(channel_id: str, thread_ts: str | None) -> list[dict]:
    """The background subagents running in this thread (thread_ts None: anywhere in the
    channel, for a DM's threads)."""
    with _lock:
        return [dict(job, id=job_id) for job_id, job in _running.items()
                if job["channel_id"] == channel_id and (thread_ts is None or job["thread_ts"] == thread_ts)]


def start(target: str, task: str, deps) -> str:
    """Start a background subagent; returns what the turn's tool call reports."""
    from agent.subagents import SUBAGENT_PROMPTS

    target = (target or "").strip().lower()
    if target not in SUBAGENT_PROMPTS:
        return f"Error: unknown subagent {target!r}. Use one of: {', '.join(SUBAGENT_PROMPTS)}."
    if not (task or "").strip():
        return "Error: the subagent needs a task."
    channel_id, thread_ts = deps.channel_id, deps.thread_ts
    with _lock:
        here = [j for j in _running.values() if j["channel_id"] == channel_id and j["thread_ts"] == thread_ts]
        if len(here) >= MAX_PER_THREAD:
            return (f"Error: {MAX_PER_THREAD} background subagents are already running in this thread; "
                    "wait for one to finish, or use delegate_to_subagent and wait for its result.")
        job_id = uuid.uuid4().hex[:8]
        owner = getattr(deps, "on_behalf_of", "") or deps.user_id
        _running[job_id] = {"channel_id": channel_id, "thread_ts": thread_ts, "target": target,
                            "task": task, "owner": owner, "started_at": time.time()}
    _executor.submit(_run, job_id, target, task, deps, owner)
    return (f"Started background subagent `{job_id}` ({target}). It keeps going after this turn ends; "
            "its result comes back to you as a system note (or wakes you in a new turn), so don't wait "
            "for it or check on it. Tell the person it's running and what you'll do with the result.")


def _run(job_id: str, target: str, task: str, deps, owner: str) -> None:
    from agent.subagents import delegate

    try:
        output = delegate(target, task, deps)
    except Exception as e:  # delegate never raises; belt and braces for the notify step
        logger.exception("Background subagent %s crashed", job_id)
        output = f"Error: the subagent crashed ({type(e).__name__})."
    finally:
        with _lock:
            _running.pop(job_id, None)
    try:
        _deliver(job_id, target, task, output, deps.channel_id, deps.thread_ts, owner)
    except Exception:
        logger.exception("Couldn't deliver background subagent %s's result", job_id)


def _deliver(job_id: str, target: str, task: str, output: str, channel_id: str, thread_ts: str,
             owner: str) -> None:
    from agent.active_runs import is_run_active
    from agent.ban_store import is_banned
    from agent.steering_store import queue_steering_message

    if owner and is_banned(owner):
        logger.info("Background subagent %s: owner %s is banned; not delivering", job_id, owner)
        return
    task_line = task if len(task) <= 300 else task[:297] + "..."
    if is_run_active(channel_id, thread_ts):
        queue_steering_message(
            channel_id, thread_ts,
            f"[SYSTEM: background subagent `{job_id}` ({target}) finished. Its task: {task_line}\n\nResult:]\n\n{output}",
            user_id="", message_ts="", owner_id=owner,
        )
        return
    from agent.background_jobs_poller import AUTOMATED_USER_ID, _dispatch_wake

    banner = ":gear: _a background subagent finished, coolton is picking this back up_"
    prompt = (f"[SYSTEM: your background subagent `{job_id}` ({target}) finished while you weren't running "
              f"a turn. Its task: {task_line}\n\nResult:]\n\n{output}\n\n[Report the result to the thread.]")
    _dispatch_wake(channel_id, thread_ts, AUTOMATED_USER_ID, banner, prompt, owner_id=owner)
