"""Triggers: run a prompt once a message gets N replies or N reactions.

"When this gets 10 :+1:, open the PR" or "once 5 people reply, summarize the thread".
A trigger watches one message and fires once: coolton runs its prompt in the thread
where it was set up (like a finished background job, agent.background_jobs_poller),
credited to the person who set it. Unfired triggers expire after EXPIRE_DAYS.

Replies are counted from message events (every channel message reaches
listeners.events.message); reactions need the app's `reaction_added` event
(listeners.events.reactions). Both only cost a Slack call when the message is watched:
the counts come from Slack itself (the message's reply_count, reactions.get), so a
restart or a missed event doesn't lose count.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

TRIGGERS_FILE = "triggers.json"
MAX_PER_USER = 10
EXPIRE_DAYS = 30
MAX_COUNT = 1000
KINDS = ("replies", "reactions")

_lock = threading.Lock()
# (channel_id, message_ts) of every watched message, so the check on each channel message
# doesn't read the file, and the file's mtime it was built from: rebuilt when the file
# changes (a save here, or another process such as an admin script writing it).
_watched: set[tuple[str, str]] | None = None
_watched_mtime: float | None = None
_LINK_RE = re.compile(r"/archives/([CGD][A-Z0-9]+)/p(\d{10})(\d{6})")


def parse_link(link: str) -> tuple[str, str] | None:
    """(channel_id, message_ts) from a Slack message link: only an https link on a slack.com
    host (it's shown as a link in settings, so nothing else may pass for one)."""
    from urllib.parse import urlparse

    parsed = urlparse((link or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (host == "slack.com" or host.endswith(".slack.com")):
        return None
    match = _LINK_RE.search(parsed.path)
    return (match.group(1), f"{match.group(2)}.{match.group(3)}") if match else None


def _load() -> list[dict]:
    triggers = load_json(TRIGGERS_FILE, default=lambda: {"triggers": []}).get("triggers")
    now = time.time()
    return [t for t in triggers or [] if isinstance(t, dict) and t.get("expires_at", 0) > now]


def _mtime() -> float | None:
    try:
        return os.stat(TRIGGERS_FILE).st_mtime
    except OSError:
        return None


def _save(triggers: list[dict]) -> None:
    global _watched, _watched_mtime
    save_json(TRIGGERS_FILE, {"triggers": triggers})
    _watched = {(t["channel_id"], t["message_ts"]) for t in triggers}
    _watched_mtime = _mtime()


def _is_watched(channel_id: str, message_ts: str) -> bool:
    global _watched, _watched_mtime
    with _lock:
        mtime = _mtime()
        if _watched is None or mtime != _watched_mtime:
            _watched = {(t["channel_id"], t["message_ts"]) for t in _load()}
            _watched_mtime = mtime
        return (channel_id, message_ts) in _watched


def _describe(t: dict) -> str:
    what = f":{t['emoji']}: reactions" if t["kind"] == "reactions" and t.get("emoji") else t["kind"]
    return f"{t['count']} {what}"


def create(user_id: str, origin_channel: str, origin_thread: str, link: str, kind: str, count: int,
           prompt: str, emoji: str = "") -> str:
    """Set up a trigger; returns what the tool reports."""
    kind = (kind or "").strip().lower()
    emoji = (emoji or "").strip().strip(":")
    if kind not in KINDS:
        return f"Error: kind must be one of {', '.join(KINDS)}."
    if not isinstance(count, int) or not 1 <= count <= MAX_COUNT:
        return f"Error: count must be a whole number from 1 to {MAX_COUNT}."
    if not (prompt or "").strip():
        return "Error: say what to do when it fires (prompt)."
    if len(prompt) > 2000:
        return "Error: prompt too long (max 2000 characters)."
    parsed = parse_link(link)
    if not parsed:
        return "Error: give the message's Slack link (https://...slack.com/archives/C.../p...)."
    channel_id, message_ts = parsed
    from agent.slack_access import channel_read_error

    refusal = channel_read_error(channel_id, origin_channel, thread_ts=message_ts, current_thread_ts=origin_thread)
    if refusal:
        return f"Error: coolton can't watch that message: {refusal}"
    trigger = {
        "id": uuid.uuid4().hex[:8], "user_id": user_id, "channel_id": channel_id, "message_ts": message_ts,
        "kind": kind, "emoji": emoji if kind == "reactions" else "", "count": count, "prompt": prompt.strip(),
        "origin_channel": origin_channel, "origin_thread": origin_thread, "link": link.strip(),
        "created_at": time.time(), "expires_at": time.time() + EXPIRE_DAYS * 86400,
    }
    with _lock:
        triggers = _load()
        if sum(1 for t in triggers if t["user_id"] == user_id) >= MAX_PER_USER:
            return f"Error: you already have {MAX_PER_USER} triggers set (the most). Cancel one first."
        triggers.append(trigger)
        _save(triggers)
    return (f"Set trigger `{trigger['id']}`: when that message gets {_describe(trigger)}, coolton runs the "
            f"prompt here. It fires once, and expires in {EXPIRE_DAYS} days if it never does.")


def user_triggers(user_id: str) -> list[dict]:
    with _lock:
        return [dict(t, description=_describe(t)) for t in _load() if t["user_id"] == user_id]


def in_thread(origin_channel: str, origin_thread: str | None) -> list[dict]:
    """Unfired triggers that will run in this thread (origin_thread None: anywhere in the
    channel), for !status."""
    with _lock:
        return [dict(t, description=_describe(t)) for t in _load() if t.get("origin_channel") == origin_channel
                and (origin_thread is None or t.get("origin_thread") == origin_thread)]


def cancel(user_id: str, trigger_id: str) -> str:
    with _lock:
        triggers = _load()
        kept = [t for t in triggers if not (t["id"] == trigger_id and t["user_id"] == user_id)]
        if len(kept) == len(triggers):
            return f"Error: you have no trigger `{trigger_id}`."
        _save(kept)
    return f"Cancelled trigger `{trigger_id}`."


def _watching(channel_id: str, message_ts: str, kind: str) -> list[dict]:
    if not _is_watched(channel_id, message_ts):
        return []
    with _lock:
        return [t for t in _load() if t["channel_id"] == channel_id and t["message_ts"] == message_ts
                and t["kind"] == kind]


def _claim(trigger_id: str) -> dict | None:
    """Remove a trigger that's about to fire, so two events can't fire it twice."""
    with _lock:
        triggers = _load()
        trigger = next((t for t in triggers if t["id"] == trigger_id), None)
        if trigger:
            _save([t for t in triggers if t["id"] != trigger_id])
        return trigger


def _reaction_count(client, trigger: dict) -> int:
    """Reactions on the watched message, not counting coolton's own (the bot and cooltonUser
    react too, e.g. :white_check_mark: when a turn finishes)."""
    response = client.reactions_get(channel=trigger["channel_id"], timestamp=trigger["message_ts"], full=True)
    reactions = (response.get("message") or {}).get("reactions") or []
    own = {os.environ.get("COOLTON_BOT_ID"), os.environ.get("COOLTON_USER_ID")} - {None, ""}
    if trigger.get("emoji"):
        reactions = [r for r in reactions if r.get("name", "").split("::")[0] == trigger["emoji"]]
    return sum(r.get("count", 0) - len(own & set(r.get("users") or [])) for r in reactions)


def _reply_count(client, trigger: dict) -> int:
    response = client.conversations_replies(channel=trigger["channel_id"], ts=trigger["message_ts"], limit=1)
    messages = response.get("messages") or []
    return int(messages[0].get("reply_count", 0)) if messages else 0


def _check(client, triggers: list[dict], count_of) -> None:
    for trigger in triggers:
        try:
            if count_of(client, trigger) < trigger["count"]:
                continue
        except Exception:
            logger.warning("Couldn't count for trigger %s", trigger["id"], exc_info=True)
            continue
        claimed = _claim(trigger["id"])
        if claimed:
            _fire(claimed)


def on_message(client, event: dict) -> None:
    """A message event: a reply to a watched message may fire its trigger. Never raises."""
    try:
        thread_ts = event.get("thread_ts")
        if not thread_ts or thread_ts == event.get("ts"):
            return
        watching = _watching(event.get("channel", ""), thread_ts, "replies")
        if watching:
            _check(client, watching, _reply_count)
    except Exception:
        logger.exception("Trigger check on a message failed")


def on_reaction(client, event: dict) -> None:
    """A reaction_added event: may fire a watched message's trigger. Never raises."""
    try:
        item = event.get("item") or {}
        if item.get("type") != "message":
            return
        watching = [t for t in _watching(item.get("channel", ""), item.get("ts", ""), "reactions")
                    if not t.get("emoji") or t["emoji"] == (event.get("reaction") or "").split("::")[0]]
        if watching:
            _check(client, watching, _reaction_count)
    except Exception:
        logger.exception("Trigger check on a reaction failed")


def _fire(trigger: dict) -> None:
    from agent.ban_store import is_banned

    if is_banned(trigger["user_id"]):
        logger.info("Trigger %s: owner is banned; not firing", trigger["id"])
        return
    from agent.background_jobs_poller import AUTOMATED_USER_ID, _dispatch_wake

    logger.info("Trigger %s fired (%s on %s)", trigger["id"], _describe(trigger), trigger["link"])
    banner = f":zap: _a trigger fired: {trigger['link']} reached {_describe(trigger)}_"
    prompt = (f"[SYSTEM: the trigger `{trigger['id']}` that <@{trigger['user_id']}> set fired: the message "
              f"{trigger['link']} reached {_describe(trigger)}. Do what they asked for when it did:]\n\n"
              f"{trigger['prompt']}")
    threading.Thread(
        target=_dispatch_wake, name=f"trigger-{trigger['id']}",
        args=(trigger["origin_channel"], trigger["origin_thread"], AUTOMATED_USER_ID, banner, prompt),
        kwargs={"owner_id": trigger["user_id"]}, daemon=True,
    ).start()
