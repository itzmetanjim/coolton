import html
import logging
import os
import re
from logging import Logger

from slack_bolt import BoltContext, Say, SayStream
from slack_sdk import WebClient

from agent import rfc_tags
from agent.code_channel_store import CODE_CHANNEL_THREAD_TS, is_code_channel
from agent.leave_thread_store import is_thread_engaged
from agent.stop_store import is_stop_command
from listeners.commands import parse_btw, parse_command, parse_handoff, respond
from listeners.events.shared import (
    handle_btw,
    handled_ban_command,
    handled_threadrip_command,
    held_by_private_hooks,
    is_ignored,
    pass_to_private_hooks,
    report_failure,
    steer_or_reserve,
    stop_thread,
)
from listeners.events.turn import release_reservation, run_agent_turn
from thread_context import conversation_store

_module_logger = logging.getLogger(__name__)

# Slack broadcast / user-group mentions: @channel, @here, @everyone, named
# user groups (e.g. <!subteam^S123|name>).
PING_GROUP_MENTION_RE = re.compile(r"<!(channel|here|everyone)>|<!subteam\^")

# Message subtypes that are still someone writing to the thread: a message with a file
# attached, and a thread reply also sent to the channel. Edits go to listeners.events.edits;
# every other subtype (deletes, joins, ...) is skipped.
_ANSWERED_SUBTYPES = {None, "file_share", "thread_broadcast"}
# Slack's notice that a channel's topic or description (purpose) changed.
_TOPIC_SUBTYPES = {"channel_topic", "channel_purpose", "group_topic", "group_purpose"}

if not os.environ.get("COOLTON_BOT_ID"):
    _module_logger.warning(
        "COOLTON_BOT_ID is not set: the guard against double-answering a mid-thread "
        "@mention (handled once by app_mentioned, then again here) is disabled."
    )


def handle_message(
    client: WebClient,
    context: BoltContext,
    event: dict,
    logger: Logger,
    say: Say,
    say_stream: SayStream,
    set_status,  # SetStatus — unused, we call API directly
):
    """Handle messages sent to the agent via DM or in threads the bot is part of."""

    # A reply to a message someone set a trigger on can fire it (agent.triggers): checked
    # for every message, before anything decides coolton won't answer this one.
    from agent import triggers
    triggers.on_message(client, event)

    # A channel's topic or description changed: its RFC 2i tags may have too.
    if event.get("subtype") in _TOPIC_SUBTYPES:
        channel = event.get("channel") or context.channel_id or ""
        rfc_tags.forget(channel)
        rfc_tags.enforce(channel, refresh=True)
        return

    # Someone edited a message: steer the run it belongs to, or offer to re-answer it.
    if event.get("subtype") == "message_changed":
        from listeners.events.edits import handle_edit
        handle_edit(client, context, event, logger)
        return

    if event.get("subtype") not in _ANSWERED_SUBTYPES or is_ignored(context, event):
        # Slack's agent Tasks tab (features.agent_view) doesn't document how a task's run
        # reaches the agent: a DM event coolton skips is logged, so a new kind shows up.
        if (event.get("channel_type") == "im" and event.get("subtype") not in _ANSWERED_SUBTYPES
                and event.get("subtype") not in ("message_changed", "message_deleted", "bot_message")):
            logger.info("Skipped DM event subtype=%r keys=%s", event.get("subtype"), sorted(event))
        return

    text = event.get("text", "")
    bot_id = os.environ.get("COOLTON_BOT_ID", "")
    is_dm = event.get("channel_type") == "im"

    # Mentions of the bot in a CHANNEL are owned by handle_app_mentioned (the
    # app_mention event) — without this guard, a mention inside an engaged thread is
    # picked up here too, launching a second coolton alongside the one from
    # app_mention. This must NOT apply to DMs: Slack never emits an app_mention event
    # for a DM (there's no separate "mention" concept in a 1:1 conversation), so a DM
    # containing "<@BOT_ID> ..." would otherwise be dropped by both handlers — owned
    # by neither.
    if not is_dm and bot_id and f"<@{bot_id}>" in text:
        return

    # A mention of the code channels bot is a mention of coolton (agent.mention_ids).
    # The code channels app's own listener gets it too when it's in the channel; the
    # first to claim it answers, so it's answered once whichever arrives first.
    from agent.mention_ids import mentions_code_channel_bot
    if not is_dm and bot_id and mentions_code_channel_bot(text):
        from listeners.events.app_mentioned import handle_app_mentioned
        handle_app_mentioned(client=client, context=context, event=event, logger=logger,
                             say=say, say_stream=say_stream, set_status=set_status)
        return

    # Asides: never process or respond to a message starting with "##" (RFC i), ";;" or
    # "aside ##" (RFC 2i), not even commands like !stop. Checked before !stop so
    # "## !stop" is ignored rather than halting runs.
    if rfc_tags.ignored_text(text):
        logger.info(f"Ignoring an aside (##, ;; or aside ##): {text[:80]}")
        return

    channel_id = context.channel_id

    # A code channel's whole-channel conversation (any message NOT inside a
    # thread) is answered as if coolton were mentioned — see
    # agent.code_channel_store. A threaded reply inside a code channel is a
    # normal, separate Slack thread and takes none of this.
    at_channel_level = not is_dm and not event.get("thread_ts") and is_code_channel(channel_id)
    thread_ts = CODE_CHANNEL_THREAD_TS if at_channel_level else (event.get("thread_ts") or event["ts"])
    user_id = context.user_id

    # !stop: immediately halt every coolton run in this thread. Only honored
    # when the bot is explicitly @-mentioned (that path lives in
    # handle_app_mentioned), in a DM, or at a code channel's channel level —
    # in all three, every message is directed at the bot. A bare "!stop" in an
    # ordinary channel thread without a mention is ignored — it must never
    # kill running coolton instances on its own. Must be the message's entire
    # content (see is_stop_command) — a normal prompt that merely contains the
    # word "!stop" must not halt anything.
    if is_stop_command(text, bot_id):
        if not is_dm and not at_channel_level:
            logger.info("Ignoring '!stop' without an @mention")
        else:
            stop_thread(say, channel_id, thread_ts)
        return

    # !threadrip [link]: the admin deleting coolton's messages in a thread. Taken
    # anywhere a message reaches coolton, mention or not: it's admin-only.
    if handled_threadrip_command(client, text, bot_id, user_id, channel_id, event):
        return

    # !help / !connections: same addressing rule as !stop (a DM or a code
    # channel's channel level; mentions go through handle_app_mentioned); the pin
    # commands also in a thread coolton follows.
    # Answered ephemerally without starting a turn.
    command = parse_command(text, bot_id)
    if command:
        # RFC 2i no-agents-as-members: no action there, a command's answer included (a
        # mention is stopped the same way in handle_app_mentioned).
        if at_channel_level and rfc_tags.enforce(channel_id):
            return
        # Pins are for the thread coolton follows, so they need no mention there either,
        # by the same RFC 2i rules as any message there (see below): not where coolton must
        # leave, and not in a thread it no longer follows (no-agent-thread-subscriptions).
        pin_here = (command.startswith(("!pin", "!unpin")) and is_thread_engaged(channel_id, thread_ts, is_dm)
                    and (is_dm or not (rfc_tags.enforce(channel_id) or rfc_tags.subscription_error(channel_id))))
        if is_dm or at_channel_level or pin_here:
            # Answered in the DM thread it was sent in; at a DM's top level (each message
            # there starts its own thread) None, which !status takes as the whole DM.
            respond(client, command, channel_id, user_id, event.get("thread_ts") if is_dm else thread_ts)
        return
    handoff = parse_handoff(text, bot_id)
    if handoff:
        if is_dm or at_channel_level:
            from agent.handoff import request as request_handoff
            request_handoff(client, *handoff, channel_id, thread_ts, user_id, event["ts"])
        return

    # !ban / !unban: only handled in a DM, same reasoning as !stop above — a
    # bare command in a channel thread without a mention is not addressed to
    # the bot at all.
    if is_dm and handled_ban_command(client, logger, text, bot_id, user_id, channel_id, event["ts"]):
        return

    # Messages starting with "<>" are only answered when the bot is explicitly
    # @-mentioned. Without a mention, ignore them even in engaged threads or
    # DMs (messages that DO mention the bot already return above and are owned
    # by handle_app_mentioned). Slack HTML-escapes literal angle brackets in
    # message text, so a user-typed "<>" arrives as "&lt;&gt;" — unescape it
    # before matching.
    stripped = html.unescape(text.strip())
    if stripped.startswith("<>"):
        logger.info(f"Ignoring '<>' message without explicit mention: {text[:80]}")
        return

    # Broadcast/user-group pings (@channel, @here, @everyone, named user
    # groups) are not addressed to the bot — a direct mention already returned
    # above. Don't process/respond to them.
    if PING_GROUP_MENTION_RE.search(text):
        logger.info(f"Ignoring ping-group mention without direct bot mention: {text[:80]}")
        return

    # Top-level channel messages are handled by app_mentioned — except at a
    # code channel's channel level, which IS the conversation and has no
    # "mention required" step to hand off to.
    if not is_dm and not at_channel_level and not event.get("thread_ts"):
        return

    # The thread of a huddle coolton is in is the huddle's chat: its voice agent reads
    # and answers it (agent.huddle), engaged or not.
    from agent import huddle
    if not is_dm and huddle.kick(client, channel_id, thread_ts, user_id, text):
        return
    if not is_dm and huddle.session_for(channel_id, thread_ts) is not None:
        # RFC 2i, as below (!kick-coolton above still works): leaving also ends the huddle.
        if rfc_tags.enforce(channel_id):
            return
        pass_to_private_hooks(event)
        # A !btw question is for its asker only: not the call's chat (or its transcript and notes).
        if (question := parse_btw(text, bot_id)) is not None:
            handle_btw(client, say, event, channel_id, thread_ts, user_id, question, is_dm=False)
        elif not held_by_private_hooks(client, event, channel_id, thread_ts):
            huddle.route_chat(channel_id, thread_ts, user_id, text)
        return

    # Channel thread replies are handled only while the bot is joined (engaged)
    # in the thread. A mid-thread mention answers once but does not join, so a
    # non-mentioned reply here means we aren't joined and should be ignored.
    # A code channel at channel level responds to everything by definition —
    # there's no engagement step to gate on.
    if not at_channel_level and not is_thread_engaged(channel_id, thread_ts, is_dm):
        logger.info(f"Ignoring message in unjoined thread {thread_ts} ({channel_id})")
        return
    # RFC 2i, checked only now that the message is one coolton would answer (every channel
    # message reaches this handler): no-agents-as-members leaves the channel and does
    # nothing else (!stop above still works: tags never override it).
    if not is_dm and rfc_tags.enforce(channel_id):
        return
    # no-agent-thread-subscriptions: a thread joined before the tag landed isn't followed
    # any more (a mention still gets an answer, through app_mentioned).
    if not is_dm and not at_channel_level and rfc_tags.subscription_error(channel_id):
        logger.info(f"Not following thread {thread_ts} in {channel_id}: no-agent-thread-subscriptions")
        return

    pass_to_private_hooks(event)

    # !btw <question>: answered only to the asker (agent.btw), never steered into a run.
    if (question := parse_btw(text, bot_id)) is not None:
        handle_btw(client, say, event, channel_id, thread_ts, user_id, question, is_dm=is_dm)
        return

    # In a channel thread coolton follows, a small model first checks the message is
    # meant for it, not people talking among themselves (agent.relevance_gate). While a
    # turn is running, every message still reaches it as steering.
    if not is_dm and not at_channel_level:
        from agent.active_runs import is_run_active
        from agent.relevance_gate import should_answer

        if not is_run_active(channel_id, thread_ts) and not should_answer(
            client, channel_id, thread_ts, event["ts"], user_id, text, bot_id,
        ):
            return

    # The opt-in prompt only fires for messages the bot is actually meant to
    # answer (DMs and engaged threads), so coolton never barges into a channel
    # or thread it wasn't part of just to ask for consent.
    from agent.policy_consent import ensure_consent
    if not ensure_consent(
        client, say, user_id=user_id, channel_id=channel_id, thread_ts=thread_ts,
        message_ts=event["ts"],
    ):
        return

    from thread_context.message_text import extra_text as _extra_text
    # What a voice or video clip on it says (agent.voice_clips), only now that they've opted in.
    from agent.voice_clips import notes_for as _clip_notes
    clip_text = _clip_notes(client, event)
    reserved_at = steer_or_reserve(client, logger, channel_id, thread_ts, text + _extra_text(event) + clip_text,
                                   user_id, event["ts"])
    if reserved_at is None:
        return

    try:
        if held_by_private_hooks(client, event, channel_id, thread_ts):
            return
        # Get conversation history
        history = conversation_store.get_history(channel_id, thread_ts)

        from agent.tools.vision import download_attached_images
        from thread_context.message_text import extra_text
        images = download_attached_images(client, event.get("files"))

        run_agent_turn(
            client=client,
            say_stream=say_stream,
            say=say,
            logger=logger,
            channel_id=channel_id,
            thread_ts=thread_ts,
            message_ts=event["ts"],
            user_id=user_id,
            user_token=context.user_token,
            # Forwards, bot cards and link previews, after what they typed (thread_context.message_text).
            text=text + extra_text(event) + clip_text,
            history=history,
            images=images,
            reserved_at=reserved_at,
        )

    except Exception as e:
        report_failure(say, logger, event, e)
    finally:
        release_reservation(client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
                            reserved_at=reserved_at, say=say, say_stream=say_stream, user_token=context.user_token)
