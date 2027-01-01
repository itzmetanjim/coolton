"""The "Re-answer" button coolton offers when someone edits a message it just answered
(listeners.events.edits): answer the edited version, in a new reply.

The button carries only which message it's about (signed, agent.signing). The text is
fetched again from Slack on click, so what's answered is what the message says now, and
only its author's click counts.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from slack_bolt import Say, SayStream

logger = logging.getLogger(__name__)

# How long after the offer the button still works.
BUTTON_TTL_SECONDS = 60 * 60
REANSWER_NOTE = "[re-answer: the person edited their earlier message; answer the new version]\n"

_used_lock = threading.Lock()
# Buttons already clicked (token -> when), so a double click answers once.
_used: dict[str, float] = {}


def _claim(token: str) -> bool:
    """Whether this is the button's first click."""
    now = time.time()
    with _used_lock:
        for t in [t for t, at in _used.items() if now - at > BUTTON_TTL_SECONDS]:
            del _used[t]
        if token in _used:
            return False
        _used[token] = now
        return True


def handle_edit_reanswer(ack, body: dict, client, respond) -> None:
    ack()
    threading.Thread(target=reanswer, args=(body, client, respond), daemon=True, name="edit-reanswer").start()


def _fetch_message(client, channel_id: str, thread_ts: str, message_ts: str) -> dict | None:
    """The message as it is now, from its thread (a top-level message is its own thread)."""
    response = client.conversations_replies(channel=channel_id, ts=thread_ts or message_ts,
                                            oldest=message_ts, latest=message_ts, inclusive=True, limit=10)
    return next((m for m in response.get("messages", []) if m.get("ts") == message_ts), None)


def reanswer(body: dict, client, respond) -> None:
    from types import SimpleNamespace

    from agent import rfc_tags, signing
    from agent.ban_store import is_banned
    from listeners.events.edits import REANSWER_PURPOSE, WRITTEN_SUBTYPES, never_taken
    from listeners.events.shared import is_ignored

    action = (body.get("actions") or [{}])[0]
    payload = signing.verify(REANSWER_PURPOSE, action.get("value", "")) or {}
    clicker = (body.get("user") or {}).get("id", "")
    channel_id, thread_ts, message_ts = payload.get("c", ""), payload.get("t", ""), payload.get("m", "")
    if not payload or not clicker or clicker != payload.get("u") or not channel_id or not message_ts:
        return
    if is_banned(clicker):
        return
    if time.time() - payload.get("at", 0) > BUTTON_TTL_SECONDS:
        _respond(respond, "That button has expired. Ask again if you'd like a new answer.")
        return
    is_dm = channel_id.startswith("D")
    if not is_dm and rfc_tags.enforce(channel_id):
        return
    if not _claim(action["value"]):
        return

    try:
        message = _fetch_message(client, channel_id, thread_ts, message_ts)
    except Exception:
        logger.exception("Couldn't fetch the edited message %s in %s", message_ts, channel_id)
        _respond(respond, "I couldn't read that message anymore.")
        return
    if (not message or message.get("user") != clicker or message.get("subtype") not in WRITTEN_SUBTYPES
            or is_ignored(SimpleNamespace(channel_id=channel_id, user_id=clicker), message)
            or rfc_tags.ignored_text(message.get("text") or "") or never_taken(message.get("text") or "")):
        _respond(respond, "I couldn't read that message anymore.")
        return
    _respond(respond, None)  # the button is used up
    _answer(client, body, message, channel_id, thread_ts, message_ts, clicker, is_dm)


def _respond(respond, text: str | None) -> None:
    """Replace the ephemeral offer with `text`, or remove it."""
    try:
        if text is None:
            respond(delete_original=True)
        else:
            respond(text=text, replace_original=True)
    except Exception:
        logger.exception("Couldn't update the re-answer offer")


def _answer(client, body: dict, message: dict, channel_id: str, thread_ts: str, message_ts: str,
            user_id: str, is_dm: bool) -> None:
    from agent.policy_consent import ensure_consent
    from agent.tools.vision import download_attached_images
    from listeners.events.shared import (
        held_by_private_hooks, pass_to_private_hooks, report_failure, steer_or_reserve,
    )
    from listeners.events.turn import release_reservation, run_agent_turn
    from thread_context import conversation_store
    from thread_context.message_text import attachments_note, extra_text

    event = {**message, "channel": channel_id, "ts": message_ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    if is_dm:
        event["channel_type"] = "im"
    say = Say(client=client, channel=channel_id, thread_ts=thread_ts or None)

    pass_to_private_hooks(event)
    if not ensure_consent(client, say, user_id=user_id, channel_id=channel_id, thread_ts=thread_ts,
                          message_ts=message_ts):
        return
    text = REANSWER_NOTE + (message.get("text") or "") + extra_text(event) + attachments_note(event)
    reserved_at = steer_or_reserve(client, logger, channel_id, thread_ts, text, user_id, message_ts)
    if reserved_at is None:
        return
    say_stream = SayStream(client=client, channel=channel_id, thread_ts=thread_ts,
                           recipient_team_id=(body.get("team") or {}).get("id"), recipient_user_id=user_id)
    try:
        if held_by_private_hooks(client, event, channel_id, thread_ts):
            return
        run_agent_turn(
            client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
            message_ts=message_ts, user_id=user_id, user_token=os.environ.get("SLACK_USER_TOKEN"),
            text=text, history=conversation_store.get_history(channel_id, thread_ts),
            images=download_attached_images(client, message.get("files")),
            say=say, say_stream=say_stream, reserved_at=reserved_at,
        )
    except Exception as e:
        report_failure(say, logger, event, e)
    finally:
        release_reservation(client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
                            reserved_at=reserved_at, say=say, say_stream=say_stream,
                            user_token=os.environ.get("SLACK_USER_TOKEN"))
