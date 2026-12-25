import threading
import time

_lock = threading.Lock()
_stop_times: dict[tuple[str, str], float] = {}

# A stop request only matters for runs that were already in flight when it was
# issued; nothing checks it after that. Anything this old can never affect a
# future run, so it's safe to drop — keeps this dict from growing forever.
_STOP_RECORD_RETENTION_SECONDS = 24 * 60 * 60


class HaltRun(Exception):
    """Raised to halt a running coolton turn immediately (skip or !stop)."""


def request_stop(channel_id: str, thread_ts: str) -> None:
    """Record a stop request for a thread. Only runs that STARTED before this
    timestamp will be halted, so a fresh message after !stop is unaffected."""
    with _lock:
        now = time.time()
        _stop_times[(channel_id, thread_ts)] = now
        stale = [
            k for k, ts in _stop_times.items()
            if now - ts > _STOP_RECORD_RETENTION_SECONDS
        ]
        for k in stale:
            del _stop_times[k]


def request_stop_channel(channel_id: str) -> None:
    """Stop every run already going in any thread of `channel_id` (coolton leaving a
    channel tagged no-agents-as-members, agent.rfc_tags)."""
    request_stop(channel_id, "*")


def stop_requested_for(channel_id: str, thread_ts: str, run_started_at: float) -> bool:
    """True if a !stop was requested in this thread, or for its whole channel, after
    this run started."""
    with _lock:
        times = [_stop_times.get((channel_id, thread_ts)), _stop_times.get((channel_id, "*"))]
        return any(ts is not None and ts > run_started_at for ts in times)


def stopped_at(channel_id: str, thread_ts: str) -> float | None:
    """When the latest !stop for this thread (or its whole channel) was requested, or None."""
    with _lock:
        times = [t for t in (_stop_times.get((channel_id, thread_ts)), _stop_times.get((channel_id, "*")))
                 if t is not None]
        return max(times) if times else None


def is_stop_command(text: str, bot_id: str = "") -> bool:
    """True if `text` IS a !stop command and nothing else — optionally preceded by an
    @-mention of the bot, with only whitespace anywhere else. A prompt that merely
    mentions "!stop" partway through a longer message (e.g. "what does !stop do?")
    must never trigger a halt; only a message whose entire content, once any leading
    mention is stripped, is exactly "!stop" counts."""
    stripped = text.strip()
    if bot_id:
        mention = f"<@{bot_id}>"
        if stripped.startswith(mention):
            stripped = stripped[len(mention):].strip()
    return stripped == "!stop"


def ended_turn_on_purpose(error: BaseException) -> str | None:
    """For a HaltRun a tool raised to end the turn by design (wait_tool, skip), the
    text to show for that step; None for a real error or a !stop interruption."""
    if not isinstance(error, HaltRun) or "!stop" in str(error):
        return None
    return {"wait": "paused; picks back up when the wait is over"}.get(str(error), "ended the turn")
