"""RFC 2i Agent Rule Tags: restrictions a channel puts on agents through its topic and
description (the purpose field), and the messages no agent answers or reads.

The spec is the Hack Club canvas "RFC 2i - Extended guidelines for AI agents in Slack"
(F0CM6FGHABB), extending RFC i. In short:

- A tag is text between `!--` and `--!`, in the topic or the description, written in
  normal characters or in Unicode tag characters (U+E0020-U+E007F, ASCII + 0xE0000).
  Only the names in TAGS exist, matched case-sensitively: anything else between the
  markers (unknown names, wrong case, spaces, an opening `!--` never closed) is ignored
  and reported by `!rfc`. DMs and group DMs have no topic, so no tags apply there.
- `no-agents-as-members`: coolton (its bot and cooltonUser) never joins, leaves when it
  finds the tag, and never rejoins. It also takes no other action there (posting,
  reacting, a huddle...). It leaves without a word, except when someone just added it by
  mentioning it: then that mention gets one short line saying why, in its thread, never
  at the channel's top level.
- `no-agent-reads`: no message content from the channel is read: search drops it, the
  history and thread tools refuse it, and its messages are never context elsewhere.
  When coolton is invoked there it may still read the invoking message and its thread,
  unless `no-agent-thread-subscriptions` is also present: then only the messages that
  mention it directly.
- `no-agent-thread-subscriptions`: coolton never joins a thread there (no auto-join from
  a starter-message mention, no join_thread_tool), and stops following threads it had
  joined. It still answers a direct mention.
- `no-agents`: exactly the three above (a fixed list).

Tags only restrict: none grants anything, and none overrides `@coolton !stop` or the
usergroup-ping rule. Metadata (name, topic, description) stays readable everywhere.

A channel's tags are cached for CACHE_SECONDS, dropped on a topic or description change
event (forget) and refreshed for every channel coolton's bot or cooltonUser is in by
poll_memberships, since Slack sends no events for channels coolton isn't in. A channel
whose metadata can't be read has unknown tags: coolton won't join it. A failed lookup of
a channel whose tags were already read keeps those tags (still no join without a fresh read).

`ignored_text` is the other half of RFC 2i: a message whose raw text starts with `;;`,
`aside ##` (any case) or RFC i's `##`, after leading whitespace, is never answered or
read as context.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace

import requests
from agent.slack_api_url import SLACK_API


logger = logging.getLogger(__name__)

MEMBERS = "no-agents-as-members"
READS = "no-agent-reads"
SUBSCRIPTIONS = "no-agent-thread-subscriptions"
NO_AGENTS = "no-agents"
TAGS = (MEMBERS, READS, SUBSCRIPTIONS, NO_AGENTS)
# What `no-agents` means: fixed, whatever tags are added to the RFC later.
NO_AGENTS_MEANS = (MEMBERS, READS, SUBSCRIPTIONS)

CACHE_SECONDS = 120
# A mention this soon after coolton was added to a channel is the one that added it.
ADDED_BY_MENTION_SECONDS = 120
# Added to a tagged channel, coolton waits this long before leaving, so the mention that
# added it can still be answered from inside (a private channel can't be posted in after).
JOIN_GRACE_SECONDS = 5.0
# Slack doesn't order a mention's event before or after the member_joined_channel event of
# the join it caused, and Bolt handles them on separate threads: a mention in a tagged
# channel coolton has no recent join for waits this long for that event before leaving.
MENTION_JOIN_WAIT_SECONDS = 3.0

_TAG_CHAR_LO, _TAG_CHAR_HI = 0xE0020, 0xE007F
_ANY_TAG_CHAR = re.compile("[\U000e0000-\U000e007f]")
# A tag's content can't itself contain `!--`, so `!-- !--no-agents--!` still finds the
# real tag (and reports the first `!--` as never closed).
_TAG = re.compile(r"!--((?:(?!!--).)*?)--!", re.DOTALL)


# --- parsing -----------------------------------------------------------------

@dataclass
class Found:
    tag: str
    field: str  # "topic" or "description"
    form: str   # "normal" or "unicode"


@dataclass
class Ignored:
    text: str
    field: str
    form: str
    why: str


def _forms(text: str) -> list[tuple[str, str]]:
    """The text as normal characters (tag characters dropped) and as its Unicode tag
    characters decoded to ASCII (other characters as breaks, so runs don't merge)."""
    normal = _ANY_TAG_CHAR.sub("", text)
    decoded = "".join(chr(ord(c) - 0xE0000) if _TAG_CHAR_LO <= ord(c) <= _TAG_CHAR_HI else "\n" for c in text)
    forms = [(normal, "normal")]
    if _ANY_TAG_CHAR.search(text):
        forms.append((decoded, "unicode"))
    return forms


def _why_ignored(name: str) -> str:
    if name.lower().strip() in TAGS and name != name.strip():
        return "spaces inside the markers"
    if name.lower() in TAGS:
        return "wrong case (tags are lowercase)"
    if not name:
        return "empty tag"
    return "unknown tag"


def parse(text: str, field_name: str) -> tuple[list[Found], list[Ignored]]:
    """The tags in one topic or description, and what was between markers but isn't one."""
    found: list[Found] = []
    ignored: list[Ignored] = []
    for value, form in _forms(text or ""):
        for match in _TAG.finditer(value):
            name = match.group(1)
            if name in TAGS:
                found.append(Found(name, field_name, form))
            else:
                ignored.append(Ignored(match.group(0), field_name, form, _why_ignored(name)))
        leftover = _TAG.sub("", value)
        if "!--" in leftover:
            ignored.append(Ignored("!--", field_name, form, "opening `!--` with no closing `--!`"))
    return found, ignored


def expand(tags: set[str]) -> set[str]:
    """The rules a set of tags puts in force (`no-agents` stands for its fixed three)."""
    rules = {t for t in tags if t != NO_AGENTS}
    if NO_AGENTS in tags:
        rules.update(NO_AGENTS_MEANS)
    return rules


@dataclass
class ChannelTags:
    channel_id: str
    known: bool = True       # False: the metadata couldn't be read (tags unknown, not absent)
    is_dm: bool = False
    found: list[Found] = field(default_factory=list)
    ignored: list[Ignored] = field(default_factory=list)
    error: str = ""          # why the last lookup failed (with known=True: these are the last known tags)

    @property
    def rules(self) -> set[str]:
        return expand({f.tag for f in self.found})

    def has(self, rule: str) -> bool:
        return rule in self.rules

    @property
    def verified(self) -> bool:
        """Read from Slack by the last lookup: not unknown, nor last known tags kept through a failed one."""
        return self.known and not self.error


def from_channel(channel: dict) -> ChannelTags:
    """Tags from a conversations.info / users.conversations channel object."""
    channel_id = channel.get("id") or ""
    if channel.get("is_im") or channel.get("is_mpim") or channel_id.startswith("D"):
        return ChannelTags(channel_id, is_dm=True)
    tags = ChannelTags(channel_id)
    for field_name, key in (("topic", "topic"), ("description", "purpose")):
        found, ignored = parse(((channel.get(key) or {}).get("value") or ""), field_name)
        tags.found += found
        tags.ignored += ignored
    return tags


# --- per-channel cache ---------------------------------------------------------

_cache: dict[str, tuple[float, ChannelTags]] = {}
_lock = threading.Lock()


def _info(channel_id: str) -> dict:
    """conversations.info, as the bot and then as cooltonUser (a private channel only one
    of them is in)."""
    error = ""
    for token in (os.environ.get("SLACK_BOT_TOKEN"), os.environ.get("SLACK_USER_TOKEN")):
        if not token:
            continue
        try:
            data = requests.get(f"{SLACK_API}/conversations.info", params={"channel": channel_id},
                                headers={"Authorization": f"Bearer {token}"}, timeout=10).json()
        except Exception as e:
            error = str(e)
            continue
        if data.get("ok"):
            return data.get("channel") or {}
        error = data.get("error") or "unknown error"
    raise LookupError(error or "no Slack token")


def remember(tags: ChannelTags) -> None:
    with _lock:
        _cache[tags.channel_id] = (time.monotonic(), tags)


def forget(channel_id: str) -> None:
    """Drop a channel's cached tags (its topic or description changed)."""
    with _lock:
        _cache.pop(channel_id, None)


def tags_for(channel_id: str, refresh: bool = False) -> ChannelTags:
    """A channel's tags, from the cache while it's fresh. Never raises: a channel whose
    metadata can't be read comes back with known=False."""
    if not channel_id or channel_id.startswith("D"):
        return ChannelTags(channel_id, is_dm=True)
    with _lock:
        cached = _cache.get(channel_id)
    if not refresh and cached and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    try:
        tags = from_channel({"id": channel_id, **_info(channel_id)})
    except Exception as e:
        if cached and cached[1].known:
            # One failed lookup (a rate limit, say) doesn't forget tags already read: they
            # keep applying, marked with the error so join_error still wants a fresh read.
            tags = replace(cached[1], error=str(e))
        else:
            tags = ChannelTags(channel_id, known=False, error=str(e))
    remember(tags)
    return tags


# --- what each rule allows -------------------------------------------------------

def member_error(channel_id: str) -> str | None:
    """None if coolton may act in (post, react, huddle...) `channel_id`, else why not."""
    if tags_for(channel_id).has(MEMBERS):
        return (f"this channel's topic or description has `!--{MEMBERS}--!` (RFC 2i), so coolton "
                "doesn't act in it")
    return None


def join_error(channel_id: str) -> str | None:
    """None if coolton (its bot or cooltonUser) may join `channel_id`, else why not.
    Unknown tags count against it: it can't join to find out (RFC 2i)."""
    tags = tags_for(channel_id, refresh=True)
    if tags.is_dm:
        return None
    if tags.has(MEMBERS):
        return f"this channel's topic or description has `!--{MEMBERS}--!` (RFC 2i), so coolton never joins it"
    if not tags.verified:
        return f"couldn't read this channel's topic and description ({tags.error}), so coolton won't join it"
    return None


def read_error(channel_id: str, current_channel_id: str = "", thread_ts: str = "",
               current_thread_ts: str = "") -> str | None:
    """None if message content from `channel_id` (the thread `thread_ts`, or the whole
    channel when it's empty) may be read for a turn in `current_channel_id` /
    `current_thread_ts`, else why not. Metadata is never restricted; this is for messages."""
    if not channel_id:
        return None
    tags = tags_for(channel_id)
    if not tags.has(READS):
        return None
    invoked_here = bool(current_channel_id and channel_id == current_channel_id and current_thread_ts)
    if invoked_here and thread_ts == current_thread_ts and not tags.has(SUBSCRIPTIONS):
        return None
    if invoked_here and tags.has(SUBSCRIPTIONS):
        return (f"this channel's topic or description has `!--{READS}--!` and "
                f"`!--{SUBSCRIPTIONS}--!` (RFC 2i): coolton may only read the messages that mention it")
    if invoked_here:
        return (f"this channel's topic or description has `!--{READS}--!` (RFC 2i): coolton may only "
                "read the thread it was asked in")
    return f"this channel's topic or description has `!--{READS}--!` (RFC 2i), so coolton doesn't read it"


def subscription_error(channel_id: str) -> str | None:
    """None if coolton may join (follow) threads in `channel_id`, else why not."""
    if tags_for(channel_id).has(SUBSCRIPTIONS):
        return (f"this channel's topic or description has `!--{SUBSCRIPTIONS}--!` (RFC 2i), so coolton "
                "can't follow threads here; mention it each time instead")
    return None


def mention_ids() -> set[str]:
    from agent.mention_ids import CODE_CHANNEL_BOT_ID

    return {i for i in (os.environ.get("COOLTON_BOT_ID", ""), CODE_CHANNEL_BOT_ID) if i}


def mentions_coolton(text: str) -> bool:
    return any(f"<@{i}" in (text or "") for i in mention_ids())


def context_allowed(channel_id: str, message: dict) -> bool:
    """Whether a message from the current thread may go into coolton's context: not an
    ignored one (`ignored_text`), and only one that mentions coolton when the channel has
    both `no-agent-reads` and `no-agent-thread-subscriptions`."""
    text = message.get("text") or ""
    if ignored_text(text):
        return False
    tags = tags_for(channel_id)
    if tags.has(READS) and tags.has(SUBSCRIPTIONS):
        return mentions_coolton(text)
    return True


# --- messages nobody answers --------------------------------------------------------

def ignored_text(text: str) -> bool:
    """A message no agent answers or reads (RFC i `##`, RFC 2i `;;` and `aside ##`, the
    last in any case), checked on the raw text after leading whitespace."""
    stripped = (text or "").lstrip()
    return stripped.startswith("##") or stripped.startswith(";;") or stripped[:8].lower() == "aside ##"


# --- leaving --------------------------------------------------------------------------

_joined_at: dict[str, float] = {}


def added(channel_id: str) -> None:
    """coolton (its bot or cooltonUser) was just added to `channel_id`; leave after
    JOIN_GRACE_SECONDS if it's tagged no-agents-as-members (the mention that added it, if
    one did, leaves sooner and says why)."""
    _joined_at[channel_id] = time.time()
    if JOIN_GRACE_SECONDS <= 0:
        enforce(channel_id, refresh=True)
        return
    timer = threading.Timer(JOIN_GRACE_SECONDS, enforce, args=(channel_id,), kwargs={"refresh": True})
    timer.daemon = True
    timer.start()


def _explain_in_thread(channel_id: str, mention: dict) -> None:
    """The one short line RFC 2i allows when leaving, as a reply to the mention that
    added coolton: in its thread, never at the channel's top level."""
    token = os.environ.get("SLACK_BOT_TOKEN")
    thread_ts = mention.get("thread_ts") or mention.get("ts")
    if not token or not thread_ts:
        return
    try:
        requests.post(f"{SLACK_API}/chat.postMessage", headers={"Authorization": f"Bearer {token}"}, json={
            "channel": channel_id, "thread_ts": thread_ts,
            "text": f"Leaving: this channel's topic or description has `!--{MEMBERS}--!`.",
        }, timeout=10)
    except Exception:
        logger.exception("rfc_tags: couldn't post the leave line in %s", channel_id)


# Every account coolton has in channels: its bot, cooltonUser, and the code channels app's bot.
MEMBER_TOKENS = ("SLACK_BOT_TOKEN", "SLACK_USER_TOKEN", "SLACK_CODE_CHANNEL_BOT_TOKEN")


def leave(channel_id: str, mention: dict | None = None) -> None:
    """Leave `channel_id` as every account of coolton's (MEMBER_TOKENS; no-agents-as-members) and stop
    anything coolton is running there. With `mention` (a message mentioning coolton that
    is being handled now and added it to the channel), first say why in its thread."""
    if mention:
        _explain_in_thread(channel_id, mention)
    _joined_at.pop(channel_id, None)
    for name in MEMBER_TOKENS:
        token = os.environ.get(name)
        if not token:
            continue
        try:
            data = requests.post(f"{SLACK_API}/conversations.leave", headers={"Authorization": f"Bearer {token}"},
                                 json={"channel": channel_id}, timeout=10).json()
            if not data.get("ok") and data.get("error") not in ("not_in_channel", "channel_not_found"):
                logger.warning("rfc_tags: %s couldn't leave %s: %s", name, channel_id, data.get("error"))
        except Exception:
            logger.exception("rfc_tags: %s couldn't leave %s", name, channel_id)
    try:
        from agent.stop_store import request_stop_channel

        request_stop_channel(channel_id)
    except Exception:
        logger.exception("rfc_tags: couldn't stop runs in %s", channel_id)
    try:
        from agent import huddle

        huddle.end_in_channel(channel_id, f"this channel's topic or description has `!--{MEMBERS}--!`")
    except Exception:
        logger.exception("rfc_tags: couldn't end huddles in %s", channel_id)
    logger.info("rfc_tags: left %s (%s)", channel_id, MEMBERS)


def _just_added(channel_id: str, wait: float = 0) -> bool:
    """Whether coolton was added to `channel_id` within ADDED_BY_MENTION_SECONDS, waiting up
    to `wait` seconds for the join's event to be seen."""
    deadline = time.monotonic() + wait
    while True:
        joined = _joined_at.get(channel_id)
        if joined is not None and time.time() - joined <= ADDED_BY_MENTION_SECONDS:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def enforce(channel_id: str, refresh: bool = False, mention: dict | None = None) -> bool:
    """Leave `channel_id` if it has no-agents-as-members. True when coolton must not act
    there (it just left, or had already). `mention` is the message mentioning coolton
    being handled now, if that's why this is checked: when coolton was added to the
    channel moments ago, that mention added it, and is told why in its thread."""
    if not channel_id or channel_id.startswith("D"):
        return False
    if tags_for(channel_id, refresh=refresh).has(MEMBERS):
        just_added = _just_added(channel_id, wait=MENTION_JOIN_WAIT_SECONDS if mention else 0)
        if just_added and mention:
            leave(channel_id, mention)
        else:
            leave(channel_id)
        return True
    return False


def poll_memberships() -> int:
    """Refresh the tags of every channel any of coolton's accounts (MEMBER_TOKENS) is in (one listing
    each, which carries topic and description) and leave any with no-agents-as-members.
    Slack sends no topic events for channels the bot isn't in. Returns how many it left."""
    left = 0
    for name in MEMBER_TOKENS:
        token = os.environ.get(name)
        if not token:
            continue
        cursor = ""
        for _ in range(50):
            params = {"types": "public_channel,private_channel", "exclude_archived": "true", "limit": 200}
            if os.environ.get("SLACK_TEAM_ID"):  # an org-wide (Enterprise Grid) install needs it
                params["team_id"] = os.environ["SLACK_TEAM_ID"]
            if cursor:
                params["cursor"] = cursor
            try:
                data = requests.get(f"{SLACK_API}/users.conversations", params=params,
                                    headers={"Authorization": f"Bearer {token}"}, timeout=20).json()
            except Exception:
                logger.exception("rfc_tags: couldn't list %s's channels", name)
                break
            if not data.get("ok"):
                logger.warning("rfc_tags: listing %s's channels failed: %s", name, data.get("error"))
                break
            for channel in data.get("channels") or []:
                tags = from_channel(channel)
                remember(tags)
                if tags.has(MEMBERS):
                    leave(tags.channel_id)
                    left += 1
            cursor = (data.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
    return left


# --- the !rfc diagnostic ------------------------------------------------------------------

def report(channel_id: str) -> str:
    """What `@coolton !rfc` answers: the tags found here, where, the rules in force, and
    anything ignored."""
    tags = tags_for(channel_id, refresh=True)
    if tags.is_dm:
        return "*RFC 2i tags*\nThis is a DM: DMs have no topic or description, so no tags apply."
    if not tags.known:
        return f"*RFC 2i tags*\nCouldn't read this channel's topic and description ({tags.error}): tags unknown."
    lines = ["*RFC 2i tags in this channel*"]
    if tags.error:
        lines.append(f"_couldn't re-read the topic and description just now ({tags.error}): these are the last known tags_")
    if tags.found:
        for f in tags.found:
            lines.append(f"• `!--{f.tag}--!` in the {f.field} ({'Unicode tag characters' if f.form == 'unicode' else 'normal characters'})")
    else:
        lines.append("• none")
    rules = tags.rules
    lines.append("*Rules in force*")
    explain = {
        MEMBERS: "won't join, leaves, and takes no action here",
        READS: "reads no messages here (when mentioned: the invoking message and its thread only)",
        SUBSCRIPTIONS: "never follows a thread here; answers mentions only",
    }
    if READS in rules and SUBSCRIPTIONS in rules:
        explain[READS] = "reads no messages here except those that mention it"
    lines += [f"• `{r}`: {explain[r]}" for r in NO_AGENTS_MEANS if r in rules] or ["• none"]
    if tags.ignored:
        lines.append("*Ignored*")
        for i in tags.ignored:
            form = " (Unicode tag characters)" if i.form == "unicode" else ""
            lines.append(f"• `{i.text}` in the {i.field}{form}: {i.why}")
    lines.append("Messages starting with `##`, `;;` or `aside ##` are never answered or read.")
    return "\n".join(lines)
