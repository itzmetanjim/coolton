"""What coolton has going in one thread, for `!status` (listeners.commands).

`snapshot` gathers it from the stores that already track each kind of work: the turn in
flight (agent.active_runs), background subagents, sandbox jobs, waits, scheduled tasks,
triggers, whether coolton follows the thread, a huddle, and the channel's RFC 2i tags.
It reads coolton's own bookkeeping only, never a message, so it's the same in a channel
tagged no-agent-reads.

The thread is shared, so the person asking sees what's running but only their own
words: a subagent's task, a command, a scheduled prompt or a trigger's prompt shows its
text only to the person who started it; everyone else sees whose it is. A wait's reason
is coolton's note to itself and is never shown.

thread_ts None means every thread of the channel (a top-level `!status` in a DM, where
each message starts its own thread and only the asker and coolton are in it).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# How much of someone's own task, command or prompt to show.
TEXT_LIMIT = 80


@dataclass
class Snapshot:
    channel_id: str
    thread_ts: str | None
    run_started_at: list[float] = field(default_factory=list)
    subagents: list[dict] = field(default_factory=list)
    jobs: list[dict] = field(default_factory=list)
    waits: list[dict] = field(default_factory=list)
    tasks: list[dict] = field(default_factory=list)
    triggers: list[dict] = field(default_factory=list)
    following: bool | None = None  # None: not asked (a whole DM) or couldn't tell
    in_huddle: bool = False
    tags: object = None             # agent.rfc_tags.ChannelTags, or None if unread
    unavailable: list[str] = field(default_factory=list)  # parts that failed to load


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT - 3] + "..."


def _person(owner: str) -> str:
    """owner if it's a Slack user id; "" for anything else (an automated turn's "AUTOMATED"),
    which would render as a broken mention."""
    owner = owner or ""
    return owner if owner[:1] in ("U", "W") and owner.isalnum() else ""


def _own_text(owner: str, viewer: str, text: str) -> str:
    return _short(text) if _person(owner) and owner == viewer else ""


def _link(link: str) -> str:
    """A trigger's message link, if it's one that can sit in `<link|text>`: it's stored as
    given, and anyone in the thread sees it here, so a `|` or `>` in it must not add text."""
    link = (link or "").strip()
    return link if link and not any(c in link for c in "<>| \n") else ""


def _in(thread_ts: str | None, item_thread: str) -> bool:
    return thread_ts is None or item_thread == thread_ts


def snapshot(channel_id: str, thread_ts: str | None, viewer: str) -> Snapshot:
    """Everything coolton has going in this thread, as `viewer` may see it. Never raises:
    a store that fails to load is named in `unavailable`."""
    snap = Snapshot(channel_id, thread_ts)

    def part(name, fill):
        try:
            fill()
        except Exception:
            logger.exception("!status: couldn't read %s for %s/%s", name, channel_id, thread_ts)
            snap.unavailable.append(name)

    def runs():
        from agent import active_runs

        if thread_ts is None:
            snap.run_started_at = sorted(active_runs.runs_in(channel_id).values())
        elif (since := active_runs.started_at(channel_id, thread_ts)) is not None:
            snap.run_started_at = [since]

    def subagents():
        from agent.background_subagents import running_in

        snap.subagents = [
            {"target": j["target"], "owner": _person(j.get("owner", "")), "started_at": j["started_at"],
             "task": _own_text(j.get("owner", ""), viewer, j.get("task", ""))}
            for j in sorted(running_in(channel_id, thread_ts), key=lambda j: j["started_at"])
        ]

    def jobs():
        from agent.background_jobs_store import list_jobs

        snap.jobs = [
            {"owner": _person(j.get("user_id", "")), "started_at": j.get("started_at") or 0,
             "command": _own_text(j.get("user_id", ""), viewer, j.get("command", "")).replace("`", "'")}
            for j in list_jobs()
            if j.get("channel_id") == channel_id and _in(thread_ts, j.get("thread_ts", ""))
        ]

    def waits():
        from agent.scheduler import waits_in

        snap.waits = [{"owner": _person(w.get("user_id", "")), "fire_at": w.get("fire_at") or 0}
                      for w in sorted(waits_in(channel_id, thread_ts), key=lambda w: w.get("fire_at") or 0)]

    def tasks():
        from agent.scheduler import tasks_in

        snap.tasks = [
            {"owner": _person(t.get("user_id", "")), "cron": t.get("cron", ""), "timezone": t.get("timezone", "UTC"),
             "paused": bool(t.get("paused")), "next_run_at": t.get("next_run_at"),
             "prompt": _own_text(t.get("user_id", ""), viewer, t.get("prompt", ""))}
            for t in tasks_in(channel_id, thread_ts)
        ]

    def triggers():
        from agent.triggers import WATCH_KINDS, in_thread

        snap.triggers = [
            # A reaction trigger's emoji is stored as given: no `<` to start a link or mention.
            {"owner": _person(t["user_id"]), "description": t["description"].replace("<", "").replace(">", ""),
             "link": _link(t.get("link", "")),
             # A channel watch (agent.triggers WATCH_KINDS) fires on the whole channel, not
             # one message; its channel id was checked when it was made.
             "watch_channel": t.get("channel_id", "") if t.get("kind") in WATCH_KINDS
             and re.fullmatch(r"[CG][A-Z0-9]+", t.get("channel_id", "")) else "",
             "prompt": _own_text(t["user_id"], viewer, t.get("prompt", ""))}
            for t in in_thread(channel_id, thread_ts)
        ]

    def following():
        if thread_ts is None:
            return
        if thread_ts == "":  # a code channel's channel level: always answered
            snap.following = True
            return
        from agent.leave_thread_store import is_thread_engaged
        from agent.rfc_tags import subscription_error

        is_dm = channel_id.startswith("D")
        # no-agent-thread-subscriptions: a thread joined before the tag landed isn't
        # followed any more (listeners.events.message), whatever the store says.
        snap.following = is_thread_engaged(channel_id, thread_ts, is_dm) and (
            is_dm or not subscription_error(channel_id))

    def huddle():
        if not thread_ts:
            return
        from agent import huddle as huddles

        snap.in_huddle = huddles.session_for(channel_id, thread_ts) is not None

    def tags():
        from agent.rfc_tags import tags_for

        snap.tags = tags_for(channel_id)

    for name, fill in (("the running turn", runs), ("background subagents", subagents),
                       ("sandbox jobs", jobs), ("waits", waits), ("scheduled tasks", tasks),
                       ("triggers", triggers), ("thread following", following), ("huddle", huddle),
                       ("RFC 2i tags", tags)):
        part(name, fill)
    return snap


def ago(seconds: float) -> str:
    """'45s', '3m 12s', '2h', '1d 3h': the largest unit and the next one if it isn't 0."""
    seconds = max(0, int(seconds))
    units = [("d", 86400), ("h", 3600), ("m", 60), ("s", 1)]
    for i, (name, size) in enumerate(units):
        if seconds >= size:
            n, rest = divmod(seconds, size)
            if i + 1 < len(units) and (m := rest // units[i + 1][1]):
                return f"{n}{name} {m}{units[i + 1][0]}"
            return f"{n}{name}"
    return "0s"


def render(snap: Snapshot, now: float | None = None) -> str:
    """The `!status` text for a snapshot."""
    now = time.time() if now is None else now
    where = "this DM" if snap.thread_ts is None else "this thread"
    lines = [f"*what coolton has going in {where}*"]

    if snap.run_started_at:
        for since in snap.run_started_at:
            lines.append(f"• working on a reply, for {ago(now - since)}")
    else:
        lines.append("• no reply in progress")
    for s in snap.subagents:
        what = f": {s['task']}" if s["task"] else (f", started for <@{s['owner']}>" if s["owner"] else "")
        lines.append(f"• background subagent ({s['target']}), running {ago(now - s['started_at'])}{what}")
    for j in snap.jobs:
        what = f": `{j['command']}`" if j["command"] else (f", started for <@{j['owner']}>" if j["owner"] else "")
        lines.append(f"• sandbox command, running {ago(now - j['started_at'])}{what}")
    for w in snap.waits:
        lines.append(f"• waiting, picks this back up in {ago(w['fire_at'] - now)}")
    for t in snap.tasks:
        # next_run_at is only moved on when the task runs, so a missed run leaves it behind.
        state = "paused" if t["paused"] else (
            f"next in {ago(t['next_run_at'] - now)}" if (t.get("next_run_at") or 0) > now else "scheduled")
        what = f": {t['prompt']}" if t["prompt"] else (f", <@{t['owner']}>'s" if t["owner"] else "")
        lines.append(f"• scheduled task `{t['cron']}` ({t['timezone']}), {state}{what}")
    for t in snap.triggers:
        what = f": {t['prompt']}" if t["prompt"] else (f", <@{t['owner']}>'s" if t["owner"] else "")
        if t.get("watch_channel"):
            lines.append(f"• channel watch: in <#{t['watch_channel']}>, on {t['description']}{what}")
            continue
        target = f"<{t['link']}|that message>" if t["link"] else "a message"
        lines.append(f"• trigger: when {target} gets {t['description']}{what}")

    if snap.following is True:
        lines.append("• i answer every message here" if snap.thread_ts == "" or snap.channel_id.startswith("D")
                     else "• i'm following this thread (answering messages here without a mention)")
    elif snap.following is False:
        lines.append("• i'm not following this thread: mention me to get an answer")
    if snap.in_huddle:
        lines.append("• i'm in this thread's huddle")

    tags = snap.tags
    if tags is not None and not getattr(tags, "is_dm", False):
        if not tags.known:
            lines.append("• RFC 2i tags: couldn't read this channel's topic and description")
        elif tags.rules:
            rules = ", ".join(f"`{r}`" for r in sorted(tags.rules))
            lines.append(f"• RFC 2i rules here: {rules} (`!rfc` explains them)")
        else:
            lines.append("• RFC 2i rules here: none")

    if snap.unavailable:
        lines.append(f"_couldn't check {', '.join(snap.unavailable)} right now_")
    return "\n".join(lines)
