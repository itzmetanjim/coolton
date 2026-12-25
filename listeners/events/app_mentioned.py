import os
from logging import Logger

from slack_bolt import BoltContext, Say, SayStream
from slack_sdk import WebClient

from agent import rfc_tags
from agent.code_channel_store import CODE_CHANNEL_THREAD_TS, is_code_channel
from agent.mention_ids import as_coolton_mention
from agent.ensure_coolton_user import ensure_coolton_user_in_channel
from agent.leave_thread_store import join_thread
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


def handle_app_mentioned(
    client: WebClient,
    context: BoltContext,
    event: dict,
    logger: Logger,
    say: Say,
    say_stream: SayStream,
    set_status,  # SetStatus — unused, we call API directly
):
    """Handle @mentions in channels."""
    try:
        channel_id = context.channel_id
        if is_ignored(context, event):
            return

        # One answer per message: coolton's app_mention and message events and the code
        # channels app's app_mention can all deliver the same mention (agent.mention_ids).
        from agent.mention_ids import claim_mention
        if event.get("ts") and not claim_mention(channel_id, event["ts"]):
            return

        text = event.get("text", "")
        # RFC i/2i: a message starting with `##`, `;;` or `aside ##` is never answered.
        if rfc_tags.ignored_text(text):
            logger.info(f"Ignoring an aside (##, ;; or aside ##): {text[:80]}")
            return
        # Commands work after a mention of either of coolton's bots (agent.mention_ids);
        # the model still gets the message exactly as written. A card button's click
        # (listeners.actions.card_prompt_actions) is never a command: its label could
        # have been written by anyone, and would run with the clicker's powers.
        command_text = "" if event.get("card_click") else as_coolton_mention(text)
        # RFC 2i no-agents-as-members: leave and do nothing else, except honor !stop.
        if (event.get("channel_type") != "im"
                and not is_stop_command(command_text, os.environ.get("COOLTON_BOT_ID", ""))
                and rfc_tags.enforce(channel_id, mention=event)):
            return
        pass_to_private_hooks(event)

        # A mention at a code channel's channel level (not inside a thread)
        # is part of that channel's single whole-channel conversation — see
        # agent.code_channel_store. A mention inside a thread within a code
        # channel is a normal, separate thread conversation and takes neither
        # branch here.
        at_channel_level = (
            event.get("channel_type") != "im"
            and not event.get("thread_ts")
            and is_code_channel(channel_id)
        )
        thread_ts = CODE_CHANNEL_THREAD_TS if at_channel_level else (event.get("thread_ts") or event["ts"])
        user_id = context.user_id
        bot_id = os.environ.get("COOLTON_BOT_ID", "")

        # !stop: immediately halt every coolton run in this thread. Must be the
        # message's entire content aside from the mention (see is_stop_command) —
        # a normal prompt that merely contains the word "!stop" must not halt
        # anything.
        if is_stop_command(command_text, bot_id):
            stop_thread(say, channel_id, thread_ts)
            return

        # !help / !connections: answered ephemerally, no turn started.
        command = parse_command(command_text, bot_id)
        if command:
            respond(client, command, channel_id, context.user_id, thread_ts)
            return
        # !handoff / !fork: a reviewed brief that starts a new thread (agent.handoff).
        handoff = parse_handoff(command_text, bot_id)
        if handoff:
            from agent.handoff import request as request_handoff
            request_handoff(client, *handoff, channel_id, thread_ts, user_id, event["ts"])
            return

        if handled_ban_command(client, logger, command_text, bot_id, user_id, channel_id, event["ts"]):
            return
        if handled_threadrip_command(client, command_text, bot_id, user_id, channel_id, event):
            return

        # A mention in the thread of a huddle coolton is in goes to the huddle's voice agent
        # (no opt-in prompt: the huddle opted in when someone approved coolton joining).
        from agent import huddle
        if huddle.kick(client, channel_id, thread_ts, user_id, "" if event.get("card_click") else text):
            return
        if huddle.session_for(channel_id, thread_ts) is not None:
            if not held_by_private_hooks(client, event, channel_id, thread_ts):
                huddle.route_chat(channel_id, thread_ts, user_id, text)
            return

        from agent.policy_consent import ensure_consent
        if not ensure_consent(
            client, say, user_id=user_id, channel_id=channel_id, thread_ts=thread_ts,
            message_ts=event["ts"],
        ):
            return

        # !btw <question>: answered only to the asker (agent.btw), never steered into a run.
        if (question := parse_btw(command_text, bot_id)) is not None:
            handle_btw(client, say, event, channel_id, thread_ts, user_id, question,
                       is_dm=event.get("channel_type") == "im", consented=True)
            return

        from thread_context.message_text import extra_text as _extra_text
        # What a voice or video clip on it says (agent.voice_clips), only now that they've opted in.
        from agent.voice_clips import notes_for as _clip_notes
        clip_text = _clip_notes(client, event)
        reserved_at = steer_or_reserve(client, logger, channel_id, thread_ts,
                                       text + _extra_text(event) + clip_text, user_id, event["ts"])
        if reserved_at is None:
            return
        try:
            if held_by_private_hooks(client, event, channel_id, thread_ts):
                return

            # Silently make sure cooltonUser is a member of this channel (not in DMs; never
            # one whose RFC 2i tags rule joining out, see ensure_coolton_user_in_channel).
            if event.get("channel_type") != "im":
                ensure_coolton_user_in_channel(client, channel_id)

            # A mention on the thread's starter message auto-joins the thread so we
            # respond to every subsequent message. A mid-thread mention answers once
            # but does NOT join — we only respond again when mentioned again. A
            # code channel's channel level has no thread to join — it already
            # responds to everything by definition.
            # Not in a channel tagged no-agent-thread-subscriptions (RFC 2i).
            if not at_channel_level and event["ts"] == thread_ts and rfc_tags.subscription_error(channel_id) is None:
                join_thread(channel_id, thread_ts)

            # The bot mention stays in the text verbatim — the model is taught to read
            # <@BOTID> as "@coolton". A bare, contentless mention ("@coolton" with nothing
            # else) still runs a real turn rather than a hardcoded canned reply — with
            # thread history prefilled (below) the model can respond to what's actually
            # going on instead of a generic greeting, and without any history it still
            # generates a natural one itself from the system prompt/personality.

            # Get conversation history
            history = conversation_store.get_history(channel_id, thread_ts)

            # Mentioned in a thread we've never been part of: pull in the earlier
            # Slack messages so the model has the conversation's context.
            if history is None and event.get("thread_ts"):
                from thread_context.thread_history import build_thread_context

                history = build_thread_context(
                    client, channel_id, thread_ts, exclude_ts=event["ts"]
                )
            # Mentioned in a thread we DO have context for, but people may have
            # kept talking since our last turn without mentioning us: add those
            # messages so we don't answer blind to them.
            elif history is not None and event.get("thread_ts"):
                last_seen_ts = conversation_store.get_last_seen_ts(channel_id, thread_ts)
                if last_seen_ts:
                    from thread_context.thread_history import build_unseen_messages

                    unseen = build_unseen_messages(
                        client, channel_id, thread_ts, last_seen_ts, exclude_ts=event["ts"], history=history,
                    )
                    if unseen:
                        logger.info(f"Adding {len(unseen) - 1} unseen thread message(s) to {channel_id}/{thread_ts}")
                        history = [*history, *unseen]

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
        finally:
            release_reservation(client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
                                reserved_at=reserved_at, say=say, say_stream=say_stream,
                                user_token=context.user_token)
    except Exception as e:
        report_failure(say, logger, event, e)
