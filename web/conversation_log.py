"""Per-conversation append-only JSONL event log for the web UI.

Each web conversation is a file at `web_conversations/<id>.jsonl`. Every line is
one JSON event with a monotonic `seq`, assigned under a per-conversation lock so
concurrent writers (a running turn, a steering message from a second tab) never
race. A separate `web_conversations/index.json` holds lightweight per-conversation
metadata (owner, title, timestamps) so listing "my conversations" doesn't require
reading every event log in full.

Subscribers (SSE connections) get new events pushed live via a plain synchronous
callback — the caller bridges thread-safety into asyncio itself (see
web.conversations), since append_event can run from a background turn thread.
A reconnecting client replays everything after its last-seen seq straight from
disk (read_events), so closing the tab and coming back never loses anything,
even across a server restart — see repair_orphaned_turns for the restart case
where a turn was killed mid-flight.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Callable

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

STORE_DIR = os.environ.get("WEB_CONVERSATIONS_DIR", "web_conversations")

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_last_seq: dict[str, int] = {}
_subscribers: dict[str, list[Callable[[dict], None]]] = {}
_subscribers_guard = threading.Lock()
_index_lock = threading.Lock()

# Conversation ids listeners.events.turn.resume_orphaned_runs is already
# re-running as of this process's startup — set synchronously from app.py
# before the web server (and its startup lifespan, which calls
# repair_orphaned_turns) is even started, so there's no race window where a
# conversation could be seen as both "being resumed" and "not yet resumed."
_resuming_conversation_ids: set[str] = set()


def set_resuming_conversation_ids(ids) -> None:
    global _resuming_conversation_ids
    _resuming_conversation_ids = set(ids)


def get_resuming_conversation_ids() -> set[str]:
    return set(_resuming_conversation_ids)


def _lock_for(conversation_id: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(conversation_id)
        if lock is None:
            lock = threading.Lock()
            _locks[conversation_id] = lock
        return lock


def _path(conversation_id: str) -> str:
    return os.path.join(STORE_DIR, f"{conversation_id}.jsonl")


def _index_path() -> str:
    return os.path.join(STORE_DIR, "index.json")


def _load_index() -> dict:
    # load_json moves a corrupt index aside (kept for recovery) instead of the next save
    # silently replacing every conversation's owner and title
    return load_json(_index_path())


def _save_index(data: dict) -> None:
    save_json(_index_path(), data)


# ---------------------------------------------------------------------------
# Conversation metadata (index.json)
# ---------------------------------------------------------------------------


def create_conversation(owner_id: str, title: str = "") -> str:
    os.makedirs(STORE_DIR, exist_ok=True)
    conversation_id = uuid.uuid4().hex[:16]
    open(_path(conversation_id), "a").close()
    now = time.time()
    with _index_lock:
        data = _load_index()
        data[conversation_id] = {
            "owner_id": owner_id, "title": title,
            "created_at": now, "updated_at": now,
        }
        _save_index(data)
    return conversation_id


def list_conversations(owner_id: str) -> list[dict]:
    with _index_lock:
        data = _load_index()
    rows = [
        {"id": cid, **meta} for cid, meta in data.items()
        if meta.get("owner_id") == owner_id
    ]
    rows.sort(key=lambda r: r.get("updated_at", 0), reverse=True)
    return rows


def search_conversations(owner_id: str, query: str, limit: int = 30) -> list[dict]:
    """`owner_id`'s conversations whose title, their messages or coolton's replies contain
    every word of `query` (case-insensitive), newest first, each with a short snippet
    around the first match."""
    words = [w for w in query.lower().split() if w][:8]
    if not words:
        return []
    found = []
    for row in list_conversations(owner_id):
        texts = [row.get("title") or ""] + [
            ev.get("text") or "" for ev in read_events(row["id"])
            if ev.get("type") in ("user_message", "agent_message") and ev.get("variant", "final") == "final"
        ]
        haystack = "\n".join(texts).lower()
        if not all(w in haystack for w in words):
            continue
        snippet = ""
        for text in texts[1:]:
            at = text.lower().find(words[0])
            if at >= 0:
                start = max(0, at - 40)
                snippet = ("…" if start else "") + " ".join(text[start:at + 80].split()) + "…"
                break
        found.append({**row, "snippet": snippet})
        if len(found) >= limit:
            break
    return found


def get_conversation_meta(conversation_id: str) -> dict | None:
    with _index_lock:
        data = _load_index()
    meta = data.get(conversation_id)
    return {"id": conversation_id, **meta} if meta else None


def is_owner(conversation_id: str, owner_id: str) -> bool:
    meta = get_conversation_meta(conversation_id)
    return bool(meta) and meta.get("owner_id") == owner_id


def set_title(conversation_id: str, title: str) -> None:
    with _index_lock:
        data = _load_index()
        if conversation_id in data:
            data[conversation_id]["title"] = title
            data[conversation_id]["updated_at"] = time.time()
            _save_index(data)


def title_from_message(text: str, limit: int = 52) -> str:
    """A conversation's name, derived from the message that opened it.

    First non-empty line, whitespace collapsed, cut on a word boundary. A
    conversation is named after what was asked, which is how the person
    remembers it — nothing here needs the model.
    """
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    line = " ".join(line.split())
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0] or line[:limit]
    return f"{cut}…"


def delete_conversation(conversation_id: str) -> bool:
    """Remove a conversation's event log and its index entry, and kill its E2B
    sandbox if it has one. Returns whether there was anything to remove.

    Without the sandbox teardown, deleting a conversation left its sandbox
    (and its github_proxy token) running indefinitely — nothing else ever
    tears one down once the conversation it belonged to is gone.
    """
    with _index_lock:
        data = _load_index()
        existed = data.pop(conversation_id, None) is not None
        if existed:
            _save_index(data)
    try:
        os.remove(_path(conversation_id))
    except OSError:
        pass
    _last_seq.pop(conversation_id, None)
    with _subscribers_guard:
        _subscribers.pop(conversation_id, None)
    try:
        from agent.sandbox_helpers import kill_thread_sandbox
        from web.runner import WEB_CHANNEL_ID
        kill_thread_sandbox(WEB_CHANNEL_ID, conversation_id)
    except Exception:
        logger.exception("Failed to kill sandbox for deleted conversation %s", conversation_id)
    return existed


def _touch_updated_at(conversation_id: str) -> None:
    with _index_lock:
        data = _load_index()
        if conversation_id in data:
            data[conversation_id]["updated_at"] = time.time()
            _save_index(data)


# ---------------------------------------------------------------------------
# Event log
# ---------------------------------------------------------------------------


def _last_seq_for(conversation_id: str) -> int:
    if conversation_id in _last_seq:
        return _last_seq[conversation_id]
    seq = 0
    path = _path(conversation_id)
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    seq = max(seq, json.loads(line).get("seq", 0))
                except (ValueError, AttributeError):
                    logger.warning("Skipping a corrupt event line in %s", path)
    _last_seq[conversation_id] = seq
    return seq


def last_seq(conversation_id: str) -> int:
    """The seq of the conversation's latest event (0 if it has none)."""
    with _lock_for(conversation_id):
        return _last_seq_for(conversation_id)


def append_event(conversation_id: str, event: dict[str, Any]) -> dict[str, Any]:
    """Append one event, assigning it the next seq + a timestamp. Returns the
    full stored event (with seq/ts filled in)."""
    lock = _lock_for(conversation_id)
    with lock:
        seq = _last_seq_for(conversation_id) + 1
        full_event = {"seq": seq, "ts": time.time(), **event}
        os.makedirs(STORE_DIR, exist_ok=True)
        with open(_path(conversation_id), "a") as f:
            f.write(json.dumps(full_event) + "\n")
        _last_seq[conversation_id] = seq
    _touch_updated_at(conversation_id)
    _notify_subscribers(conversation_id, full_event)
    return full_event


def read_events(conversation_id: str, after: int = 0) -> list[dict[str, Any]]:
    path = _path(conversation_id)
    events: list[dict[str, Any]] = []
    if not os.path.exists(path):
        return events
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("seq", 0) > after:
                events.append(ev)
    return events


def subscribe(conversation_id: str, callback: Callable[[dict], None]) -> Callable[[], None]:
    """Register `callback(event)` for every future append_event on this
    conversation. Returns an unsubscribe function."""
    with _subscribers_guard:
        _subscribers.setdefault(conversation_id, []).append(callback)

    def unsubscribe() -> None:
        with _subscribers_guard:
            lst = _subscribers.get(conversation_id)
            if lst and callback in lst:
                lst.remove(callback)

    return unsubscribe


def _notify_subscribers(conversation_id: str, event: dict) -> None:
    with _subscribers_guard:
        callbacks = list(_subscribers.get(conversation_id, []))
    for cb in callbacks:
        try:
            cb(event)
        except Exception:
            logger.exception("Web conversation subscriber callback failed for %s", conversation_id)


def repair_orphaned_turns(skip_conversation_ids: set[str] | None = None) -> int:
    """Startup repair: any conversation whose last turn_start has no matching
    turn_end (the server died mid-turn) gets a synthetic error turn_end appended,
    so a restart can never leave a spinner stuck forever. Returns how many
    conversations were repaired.

    `skip_conversation_ids` excludes conversations that listeners.events.turn.
    resume_orphaned_runs (agent.inflight_runs) is already re-running instead of
    erroring out — set once, synchronously, before the web server (and this
    function's caller, its startup lifespan) ever starts, so there's no race
    between "mark it errored" and "it's actively being resumed."
    """
    if not os.path.isdir(STORE_DIR):
        return 0
    skip_conversation_ids = skip_conversation_ids or set()
    repaired = 0
    for name in os.listdir(STORE_DIR):
        if not name.endswith(".jsonl"):
            continue
        conversation_id = name[: -len(".jsonl")]
        if conversation_id in skip_conversation_ids:
            continue
        events = read_events(conversation_id)
        last_start = None
        last_end = None
        for ev in events:
            if ev.get("type") == "turn_start":
                last_start = ev["seq"]
            elif ev.get("type") == "turn_end":
                last_end = ev["seq"]
        if last_start is not None and (last_end is None or last_end < last_start):
            append_event(conversation_id, {
                "type": "turn_end", "state": "error", "reason": "server restarted",
            })
            repaired += 1
    if repaired:
        logger.warning("Repaired %d web conversation(s) with a turn orphaned by a restart", repaired)
    return repaired
