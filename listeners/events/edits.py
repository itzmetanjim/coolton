"""Someone edited a message coolton is working on or just answered (Slack's message_changed).

- While a turn is running in the thread, the edit is folded into it as steering, showing
  what the message said before and what it says now. Only an edit to the message the turn
  is answering, or by the person it's for, counts: anyone else editing their own chatter
  mid-run isn't something coolton was asked about.
- If coolton answered that exact message in the last 15 minutes (agent.answered_messages),
  its author gets an ephemeral "Re-answer with your edit?" button
  (listeners.actions.edit_actions), which answers the edited version in a new reply.

message_changed fires constantly for things that aren't edits: coolton's own streamed and
chat_update'd messages, link unfurls, a thread parent's reply count. Those are dropped
before anything touches Slack or a store, so they cost next to nothing.
"""
from __future__ import annotations

import html
import os
import time
from logging import Logger
from types import SimpleNamespace

from agent import rfc_tags

# Message subtypes that are someone writing: a plain message, one with a file attached, and a
# thread reply also sent to the channel (listeners.events.message answers only these).
WRITTEN_SUBTYPES = {None, "file_share", "thread_broadcast"}
# What steering shows of the message before the edit.
_OLD_TEXT_LIMIT = 500
REANSWER_PURPOSE = "edit_reanswer"


def _coolton_user_ids() -> set[str]:
    return {u for u in (os.environ.get("COOLTON_BOT_ID", ""), os.environ.get("COOLTON_USER_ID", "")) if u}


def _is_real_edit(new: dict, old: dict) -> bool:
    """A person changed the words of their message (not an unfurl, reply count or bot update)."""
    return bool(
        new.get("user") and new.get("ts")
        and not new.get("bot_id")
        and new.get("subtype") in WRITTEN_SUBTYPES
        and "edited" in new
        # Its author's edit, not an admin rewriting someone else's message.
        and (new["edited"] or {}).get("user", new.get("user")) == new.get("user")
        and (new.get("text") or "") != (old.get("text") or "")
        and new["user"] not in _coolton_user_ids()
    )


def never_taken(text: str) -> bool:
    """An edit that turns a message into a !command never runs it, or steers with it. Nor
    does one into what message.py never answers without a mention: a "<>" message, or an
    @channel / @here / user-group ping."""
    from agent.ban_store import parse_ban_command
    from agent.stop_store import is_stop_command
    from agent.thread_rip import parse_threadrip
    from listeners.commands import parse_btw, parse_command, parse_handoff
    from listeners.events.message import PING_GROUP_MENTION_RE

    bot_id = os.environ.get("COOLTON_BOT_ID", "")
    if is_stop_command(text, bot_id) or parse_command(text, bot_id) or parse_btw(text, bot_id) is not None \
            or parse_handoff(text, bot_id) \
            or parse_ban_command(text, bot_id) or parse_threadrip(text, bot_id)[0]:
        return True
    mentioned = bool(bot_id) and f"<@{bot_id}>" in text
    return not mentioned and bool(html.unescape(text.strip()).startswith("<>")
                                  or PING_GROUP_MENTION_RE.search(text))


def steering_text(old_text: str, new_text: str) -> str:
    old = old_text if len(old_text) <= _OLD_TEXT_LIMIT else old_text[:_OLD_TEXT_LIMIT] + "…"
    return f"(edited their message) was: {old}\nnow: {new_text}"


def handle_edit(client, context, event: dict, logger: Logger) -> None:
    """Handle one message_changed event (see the module docstring)."""
    new = event.get("message") or {}
    old = event.get("previous_message") or {}
    if not _is_real_edit(new, old):
        return
    new_text, old_text = new.get("text") or "", old.get("text") or ""
    # An aside (##, ;;) is never read, before or after the edit.
    if rfc_tags.ignored_text(new_text) or rfc_tags.ignored_text(old_text) or never_taken(new_text):
        return

    channel_id = event.get("channel") or getattr(context, "channel_id", "") or ""
    user_id = new["user"]
    is_dm = event.get("channel_type") == "im" or channel_id.startswith("D")
    synth = {**new, "channel": channel_id, "channel_type": event.get("channel_type"), "ts": new["ts"]}

    from listeners.events.shared import is_ignored
    if not channel_id or is_ignored(SimpleNamespace(channel_id=channel_id, user_id=user_id), synth):
        return

    from agent.code_channel_store import CODE_CHANNEL_THREAD_TS, is_code_channel
    at_channel_level = not is_dm and not new.get("thread_ts") and is_code_channel(channel_id)
    thread_ts = CODE_CHANNEL_THREAD_TS if at_channel_level else (new.get("thread_ts") or new["ts"])

    if not is_dm and rfc_tags.enforce(channel_id):
        return
    # A huddle's thread is its voice session's chat (message.py), not a text conversation.
    from agent import huddle
    if not is_dm and huddle.session_for(channel_id, thread_ts) is not None:
        return
    from agent.policy_consent import has_consent
    if not has_consent(user_id):
        return

    from agent.active_runs import is_run_active
    if is_run_active(channel_id, thread_ts):
        _steer(client, logger, synth, channel_id, thread_ts, user_id, old_text, new_text,
               follows_thread=is_dm or at_channel_level)
    else:
        _offer_reanswer(client, logger, channel_id, thread_ts, new["ts"], user_id)


def _steer(client, logger, synth: dict, channel_id: str, thread_ts: str, user_id: str,
           old_text: str, new_text: str, *, follows_thread: bool) -> None:
    from agent import inflight_runs
    from agent.leave_thread_store import is_thread_engaged
    from agent.steering_store import queue_steering_message
    from listeners.events.shared import _react_done, pass_to_private_hooks

    turn = inflight_runs.current(channel_id, thread_ts) or {}
    if turn.get("message_ts") != synth["ts"]:
        # Not the message the turn answers: only its requester's edits count, and only where
        # coolton would have taken their new message as steering (message.py's gate).
        if user_id not in {turn.get("user_id"), turn.get("on_behalf_of")} - {None, ""}:
            return
        if not follows_thread and (not is_thread_engaged(channel_id, thread_ts)
                                   or rfc_tags.subscription_error(channel_id)):
            return
    pass_to_private_hooks(synth)
    logger.info(f"Steering an edit into the active run {channel_id}/{thread_ts}")
    queue_steering_message(channel_id, thread_ts, steering_text(old_text, new_text), user_id, synth["ts"])
    _react_done(client, logger, channel_id, synth["ts"])


def _offer_reanswer(client, logger, channel_id: str, thread_ts: str, message_ts: str, user_id: str) -> None:
    from agent import answered_messages, signing

    entry = answered_messages.recent(channel_id, message_ts)
    if not entry or entry["user_id"] != user_id:
        return
    # The conversation coolton answered it in: a code channel's channel-level message
    # someone later replied to in a thread now carries that thread's ts instead.
    thread_ts = entry["thread_ts"]
    # The button's value is signed (agent.signing); with no secret nothing would verify.
    if not os.environ.get("COOLTON_WEB_SECRET"):
        return
    if not answered_messages.claim_offer(channel_id, message_ts):
        return
    token = signing.sign(REANSWER_PURPOSE, {
        "c": channel_id, "t": thread_ts, "m": message_ts, "u": user_id, "at": int(time.time()),
    })
    text = "You edited a message I already answered. Re-answer with your edit?"
    try:
        client.chat_postEphemeral(
            channel=channel_id, user=user_id, thread_ts=thread_ts or None, text=text,
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {"type": "actions", "elements": [{
                    "type": "button", "action_id": "edit_reanswer", "value": token,
                    "text": {"type": "plain_text", "text": "Re-answer"},
                }]},
            ],
        )
    except Exception:
        answered_messages.unclaim_offer(channel_id, message_ts)
        logger.exception("Couldn't offer a re-answer for an edit in %s", channel_id)
