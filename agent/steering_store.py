"""Messages sent into a thread while a coolton turn there is still running.

Every such message (from anyone in the thread, or a system note: a background job
finishing, a wait ending, with user_id "") is folded into that turn's next tool
result (agent.plan_block / agent.surfaces.web_hooks) instead of racing a second
turn. One from someone other than the person the turn is for is labelled as such
(plan_block.steering_note), so it isn't taken as theirs. Anything still queued when
the turn ends gets a turn of its own (listeners.events.turn).
"""
import threading
import time

_lock = threading.Lock()
_queued: dict[tuple[str, str], list[dict]] = {}


def queue_steering_message(
    channel_id: str, thread_ts: str, text: str, user_id: str, message_ts: str = "", owner_id: str = ""
) -> None:
    """Record a message sent into a thread coolton is already working in. A system note
    (user_id "") names in `owner_id` whose job, wait or subagent it is: if it outlives the
    run, its own turn runs for them (listeners.events.turn)."""
    with _lock:
        _queued.setdefault((channel_id, thread_ts), []).append({
            "text": text, "user_id": user_id, "message_ts": message_ts, "queued_at": time.time(),
            "owner_id": owner_id,
        })


def peek_steering_messages(channel_id: str, thread_ts: str) -> list[dict]:
    """The queued messages, in order, without taking them."""
    with _lock:
        return list(_queued.get((channel_id, thread_ts), []))


def take_steering_messages(channel_id: str, thread_ts: str, only_from: set[str] | None = None) -> list[dict]:
    """Remove and return the queued messages, in order, for the running turn to fold in.
    With `only_from`, just those from these senders (and system notes, user_id ""): the
    rest stay queued, for a turn of their own afterwards (agent.turn_guard)."""
    with _lock:
        if only_from is None:
            return _queued.pop((channel_id, thread_ts), [])
        queued = _queued.get((channel_id, thread_ts), [])
        taken = [m for m in queued if not m["user_id"] or m["user_id"] in only_from]
        left = [m for m in queued if m["user_id"] and m["user_id"] not in only_from]
        if left:
            _queued[(channel_id, thread_ts)] = left
        else:
            _queued.pop((channel_id, thread_ts), None)
        return taken


def take_next_sender_messages(channel_id: str, thread_ts: str) -> list[dict]:
    """Remove and return the first queued message and every message right after it
    from the same sender (one turn's worth; system notes, by the same owner); the rest
    stay queued, in order."""
    def sender(m: dict) -> tuple[str, str]:
        return m["user_id"], m.get("owner_id", "")

    with _lock:
        queued = _queued.get((channel_id, thread_ts), [])
        if not queued:
            return []
        first = sender(queued[0])
        count = next((i for i, m in enumerate(queued) if sender(m) != first), len(queued))
        taken, left = queued[:count], queued[count:]
        if left:
            _queued[(channel_id, thread_ts)] = left
        else:
            _queued.pop((channel_id, thread_ts), None)
        return taken


def drop_queued_before(channel_id: str, thread_ts: str, before: float) -> int:
    """Drop what was queued at or before `before` (a !stop's time), keeping anything sent
    after it. Returns how many were dropped."""
    with _lock:
        queued = _queued.get((channel_id, thread_ts), [])
        left = [m for m in queued if m["queued_at"] > before]
        if left:
            _queued[(channel_id, thread_ts)] = left
        else:
            _queued.pop((channel_id, thread_ts), None)
        return len(queued) - len(left)


def clear_steering_messages(channel_id: str, thread_ts: str) -> None:
    with _lock:
        _queued.pop((channel_id, thread_ts), None)
