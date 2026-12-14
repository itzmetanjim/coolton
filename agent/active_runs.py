import threading
import time

_lock = threading.Lock()
_active_since: dict[tuple[str, str], float] = {}

# A run that "started" this long ago and never called mark_run_finished (e.g.
# it crashed hard enough to skip the finally block) is presumed dead — this
# stops a stuck entry from silently steering every future message in the
# thread into a queue nothing will ever drain. Far past any real turn: with
# subagents and 30-minute commands a live one can take well over an hour, and
# treating it as dead starts a second turn alongside it.
_STALE_AFTER_SECONDS = 6 * 60 * 60


def mark_run_started(channel_id: str, thread_ts: str, started_at: float) -> None:
    with _lock:
        _active_since[(channel_id, thread_ts)] = started_at


def mark_run_finished(channel_id: str, thread_ts: str, started_at: float) -> None:
    """Clear the thread's mark if it is still this run's (the one that started at
    `started_at`), not a newer run's that started after this one went stale."""
    with _lock:
        if _active_since.get((channel_id, thread_ts)) == started_at:
            del _active_since[(channel_id, thread_ts)]


def is_run_active(channel_id: str, thread_ts: str) -> bool:
    """True if a coolton run is currently in flight for this thread."""
    return started_at(channel_id, thread_ts) is not None


def started_at(channel_id: str, thread_ts: str) -> float | None:
    """When the run in flight for this thread started (time.time()), or None."""
    with _lock:
        since = _active_since.get((channel_id, thread_ts))
        if since is None:
            return None
        if time.time() - since > _STALE_AFTER_SECONDS:
            del _active_since[(channel_id, thread_ts)]
            return None
        return since


def runs_in(channel_id: str) -> dict[str, float]:
    """thread_ts -> start time of every run in flight in this channel (a DM's threads)."""
    with _lock:
        threads = [t for (c, t) in _active_since if c == channel_id]
    return {t: since for t in threads if (since := started_at(channel_id, t)) is not None}
