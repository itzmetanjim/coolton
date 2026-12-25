import threading
import time
from contextlib import contextmanager

# Reentrant, so a caller holding it (atomically) can still use the functions below.
_lock = threading.RLock()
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


def start_unless_active(channel_id: str, thread_ts: str, started_at: float, if_active=None) -> bool:
    """Mark a run as started at `started_at`, unless one is already in flight in this
    thread: then call `if_active()` (queue the message for that run) and return False.
    One step under the lock, so two messages arriving together can't both start a turn,
    and the run in flight can't finish between the check and the queuing (its end drains
    the queue only after mark_run_finished, which waits for this)."""
    with _lock:
        if _started_at_locked(channel_id, thread_ts) is not None:
            if if_active is not None:
                if_active()
            return False
        _active_since[(channel_id, thread_ts)] = started_at
        return True


@contextmanager
def atomically():
    """Hold while checking a thread's run and acting on the answer (queuing a steer, or
    marking a new run), so no run can start or finish in between."""
    with _lock:
        yield


def mark_run_finished(channel_id: str, thread_ts: str, started_at: float) -> bool:
    """Clear the thread's mark if it is still this run's (the one that started at
    `started_at`), not a newer run's that started after this one went stale. Returns
    whether it was still this run's mark."""
    with _lock:
        if _active_since.get((channel_id, thread_ts)) == started_at:
            del _active_since[(channel_id, thread_ts)]
            return True
        return False


def is_run_active(channel_id: str, thread_ts: str) -> bool:
    """True if a coolton run is currently in flight for this thread."""
    return started_at(channel_id, thread_ts) is not None


def started_at(channel_id: str, thread_ts: str) -> float | None:
    """When the run in flight for this thread started (time.time()), or None."""
    with _lock:
        return _started_at_locked(channel_id, thread_ts)


def _started_at_locked(channel_id: str, thread_ts: str) -> float | None:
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
