"""Messages sent into a thread while a coolton turn there is still running.

Every such message (from anyone in the thread, or a system note: a background job
finishing, a wait ending, with user_id "") is folded into that turn's next tool
result (agent.plan_block / agent.surfaces.web_hooks) instead of racing a second
turn. One from someone other than the person the turn is for is labelled as such
(plan_block.steering_note), so it isn't taken as theirs. A system note can name whose
background work it's about (`owner`) and a third party whose words it quotes
(`steered_by`, a channel watch's matched message): to a turn for anyone else it counts
as their message (agent.turn_guard). Anything still queued when the turn ends gets a
turn of its own (listeners.events.turn).
"""
import threading
import time

_lock = threading.Lock()
_queued: dict[tuple[str, str], list[dict]] = {}


def queue_steering_message(
    channel_id: str, thread_ts: str, text: str, user_id: str, message_ts: str = "",
    owner: str = "", steered_by: str = "",
) -> None:
    """Record a message sent into a thread coolton is already working in. A system note
    (user_id "") names in `owner` whose job, wait or subagent it is: if it outlives the
    run, its own turn runs for them (listeners.events.turn)."""
    with _lock:
        _queued.setdefault((channel_id, thread_ts), []).append({
            "text": text, "user_id": user_id, "message_ts": message_ts, "queued_at": time.time(),
            "owner": owner, "steered_by": steered_by,
        })


def people_behind(message: dict) -> list[str]:
    """Whose words or work a queued message carries: its sender, or for a system note
    its owner and anyone it quotes."""
    if message.get("user_id"):
        return [message["user_id"]]
    return [p for p in (message.get("steered_by", ""), message.get("owner", "")) if p]


def peek_steering_messages(channel_id: str, thread_ts: str) -> list[dict]:
    """The queued messages, in order, without taking them."""
    with _lock:
        return list(_queued.get((channel_id, thread_ts), []))


def take_steering_messages(channel_id: str, thread_ts: str, only_from: set[str] | None = None) -> list[dict]:
    """Remove and return the queued messages, in order, for the running turn to fold in.
    With `only_from`, just those from these senders (and system notes about their own work
    or nobody's, people_behind): the rest stay queued, for a turn of their own afterwards
    (agent.turn_guard)."""
    with _lock:
        if only_from is None:
            return _queued.pop((channel_id, thread_ts), [])
        queued = _queued.get((channel_id, thread_ts), [])
        taken = [m for m in queued if all(p in only_from for p in people_behind(m))]
        left = [m for m in queued if not all(p in only_from for p in people_behind(m))]
        if left:
            _queued[(channel_id, thread_ts)] = left
        else:
            _queued.pop((channel_id, thread_ts), None)
        return taken


def take_next_sender_messages(channel_id: str, thread_ts: str) -> list[dict]:
    """Remove and return the first queued message and every message right after it
    from the same sender (one turn's worth; system notes about the same people's work
    together); the rest stay queued, in order."""
    def key(m):
        return m["user_id"], m.get("owner", ""), m.get("steered_by", "")

    with _lock:
        queued = _queued.get((channel_id, thread_ts), [])
        if not queued:
            return []
        sender = key(queued[0])
        count = next((i for i, m in enumerate(queued) if key(m) != sender), len(queued))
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
