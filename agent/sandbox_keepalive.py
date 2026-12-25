# agent/sandbox_keepalive.py
"""Delayed sandbox pause for live VNC streams.

Without this, a sandbox action (e.g. `run_linux_command`) pauses the sandbox the
instant it returns — fine normally, but with a VNC stream open that means the viewer
watches for the ~2 seconds a command takes and then goes dark, which defeats the
point of a *live* view. While a stream is active (AgentDeps.sandbox_keepalive_seconds
> 0), sandbox-touching tools call `arm()` instead of pausing immediately: it (re)starts
a countdown to auto-pause, so the sandbox only actually pauses after that many seconds
of no further activity. Every action resets the countdown.

Always canceled by `cancel()` at the end of a turn (agent.agent.run_agent's finally
block already force-pauses unconditionally there) so a stray timer never outlives the
turn that armed it or pauses a sandbox a later turn is still using.
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_timers: dict[tuple[str, str], threading.Timer] = {}
# Until when a countdown that holds the sandbox open (a live stream, a person's desktop
# control, an explicit keepalive) runs: nothing but the countdown or the end of the turn
# pauses it then (agent.sandbox_helpers.held_open). A background job's countdown only
# keeps it warm, and its poller pauses it as soon as the job ends.
_held_until: dict[tuple[str, str], float] = {}


def _pause(channel_id: str, thread_ts: str) -> None:
    with _lock:
        _timers.pop((channel_id, thread_ts), None)
        _held_until.pop((channel_id, thread_ts), None)
    # A command still running (e.g. a long one a parallel subagent started) keeps it up;
    # that command pauses the sandbox itself when it's done.
    from agent.sandbox_helpers import pause_if_idle

    try:
        pause_if_idle(channel_id, thread_ts)
    except Exception as e:
        logger.warning(f"sandbox keepalive auto-pause failed for {channel_id}/{thread_ts}: {e}")


def arm(channel_id: str, thread_ts: str, seconds: float) -> None:
    """(Re)start the countdown to auto-pause, canceling any countdown already running
    for this thread first — call this from every sandbox action instead of pausing
    immediately, and it behaves as a reset each time. Until it ends the sandbox is held
    open (see _held_until)."""
    _arm(channel_id, thread_ts, seconds, hold=True)


def keep_warm(channel_id: str, thread_ts: str, seconds: float) -> None:
    """arm for a background job: the countdown keeps the sandbox warm without holding it
    open, and never cuts short one that does."""
    _arm(channel_id, thread_ts, seconds, hold=False)


def _arm(channel_id: str, thread_ts: str, seconds: float, hold: bool) -> None:
    key = (channel_id, thread_ts)
    with _lock:
        if not hold and seconds > 0:  # never ends a countdown that holds it open early
            seconds = max(seconds, _held_until.get(key, 0.0) - time.monotonic())
        old = _timers.pop(key, None)
        if old:
            old.cancel()
        if seconds > 0:
            t = threading.Timer(seconds, _pause, args=(channel_id, thread_ts))
            t.daemon = True
            _timers[key] = t
            if hold:
                _held_until[key] = time.monotonic() + seconds
            t.start()
        else:
            _held_until.pop(key, None)


def holding(channel_id: str, thread_ts: str) -> bool:
    """Whether a countdown that holds the sandbox open is running for this thread."""
    with _lock:
        until = _held_until.get((channel_id, thread_ts))
    return until is not None and time.monotonic() < until


def cancel(channel_id: str, thread_ts: str) -> None:
    """Stop any pending countdown without pausing — the caller is responsible for
    pausing itself right after (e.g. end-of-turn cleanup)."""
    key = (channel_id, thread_ts)
    with _lock:
        old = _timers.pop(key, None)
        _held_until.pop(key, None)
        if old:
            old.cancel()
