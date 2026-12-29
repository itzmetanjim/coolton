"""Slack messages coolton answered in the last little while, so an edit to one of them can
offer to answer the new version (listeners.events.edits).

In memory only: a restart forgets them, and an edit afterwards just isn't offered a
re-answer. Recorded by listeners.events.turn.run_agent_turn once a reply is posted.
"""
import threading
import time

# How long after coolton answers a message an edit to it still offers a re-answer.
WINDOW_SECONDS = 15 * 60

_lock = threading.Lock()
# (channel_id, message_ts) -> {"thread_ts", "user_id", "finished_at", "offered_at"}
_answered: dict[tuple[str, str], dict] = {}


def _prune(now: float) -> None:
    for key in [k for k, v in _answered.items() if now - v["finished_at"] > WINDOW_SECONDS]:
        del _answered[key]


def record(channel_id: str, message_ts: str, thread_ts: str, user_id: str) -> None:
    """coolton just answered `message_ts`, sent by `user_id`."""
    if not channel_id or not message_ts or not user_id:
        return
    now = time.time()
    with _lock:
        _prune(now)
        _answered[(channel_id, message_ts)] = {
            "thread_ts": thread_ts, "user_id": user_id, "finished_at": now, "offered_at": 0.0,
        }


def recent(channel_id: str, message_ts: str) -> dict | None:
    """The record of coolton's answer to this message, if it was in the last WINDOW_SECONDS."""
    with _lock:
        entry = _answered.get((channel_id, message_ts))
        if entry is None:
            return None
        if time.time() - entry["finished_at"] > WINDOW_SECONDS:
            del _answered[(channel_id, message_ts)]
            return None
        return dict(entry)


def claim_offer(channel_id: str, message_ts: str, every: float = 120.0) -> bool:
    """Whether to offer a re-answer for an edit to this message now: at most once every
    `every` seconds, so a few quick edits in a row don't stack up prompts."""
    now = time.time()
    with _lock:
        entry = _answered.get((channel_id, message_ts))
        if entry is None or now - entry["offered_at"] < every:
            return False
        entry["offered_at"] = now
        return True


def unclaim_offer(channel_id: str, message_ts: str) -> None:
    """The offer claim_offer allowed couldn't be posted: let the next edit try again."""
    with _lock:
        entry = _answered.get((channel_id, message_ts))
        if entry is not None:
            entry["offered_at"] = 0.0


def clear() -> None:
    with _lock:
        _answered.clear()
