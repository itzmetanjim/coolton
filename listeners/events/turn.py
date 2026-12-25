"""Shared turn-execution logic for the message and app_mention handlers.

Both events feed the same pipeline after they've decided to respond:
status set, deps built, plan message posted, agent run, response streamed,
history persisted, kevinton spawned. This keeps that pipeline in one place.
"""

import time
from logging import Logger

from slack_bolt import Say, SayStream
from slack_sdk import WebClient

import agent.thread_status as thread_status
from agent import AgentDeps, run_agent
from agent.message_split import MARKDOWN_LIMIT, split_markdown
from agent.redact import redact as _redact
from agent.platforms.web import WebPlatform
from agent.surface import get_surface as _surface
from thread_context import conversation_store, conversation_trace_store
from listeners.views.feedback_builder import build_feedback_blocks


# run_agent_turn recurses into itself (via the `finally` block below) to drain
# a message stranded in the steering queue by the run that's ending. Each
# recursive call is a real stack frame, not a loop — bound how deep that can
# go so a pathological run of stranding (a bug elsewhere re-queuing messages
# faster than turns can drain them, or just enough near-simultaneous messages
# racing the same !stop window) can never grow the stack unboundedly.
_MAX_STRANDED_RECURSION_DEPTH = 25


def _stream_top_level(client: WebClient, logger: Logger, channel_id: str, user_id: str,
                      output: str, feedback_blocks) -> bool:
    """Send `output` as a top-level streamed message (with the feedback buttons), as a
    code channel's channel-level conversation allows. Returns whether it was sent."""
    try:
        channel = client.conversations_info(channel=channel_id).get("channel") or {}
        team_id = channel.get("context_team_id")
        started = client.api_call("chat.startStream", json={
            "channel": channel_id, "markdown_text": output,
            **({"recipient_team_id": team_id, "recipient_user_id": user_id} if team_id else {}),
        }).data
        blocks = [b.to_dict() if hasattr(b, "to_dict") else b for b in feedback_blocks]
        client.api_call("chat.stopStream", json={"channel": channel_id, "ts": started["ts"], "blocks": blocks})
        return True
    except Exception as e:
        logger.warning(f"Top-level stream in {channel_id} failed ({e}); posting it instead")
        return False


def _post_fallback_response(
    *, client: WebClient, logger: Logger, channel_id: str, thread_ts: str,
    output: str, feedback_blocks,
) -> None:
    """Deliver a response with regular chat.postMessage, split into parts that each fit
    one message (agent.message_split), when it can't be streamed.

    Uses markdown_text (not text) so the model's GFM-style output (**bold**,
    [links](url), etc.) actually renders — plain `text` is parsed as Slack's
    own mrkdwn dialect, not standard Markdown, and would show literal
    asterisks/brackets instead of formatting.
    """
    # thread_ts="" is a code channel's channel-level conversation (see
    # agent.code_channel_store) — coerce to None so this posts at channel
    # level instead of threading under a "" ts.
    thread_ts = thread_ts or None
    for part in split_markdown(output):
        client.chat_postMessage(channel=channel_id, thread_ts=thread_ts, markdown_text=part)
    try:
        client.chat_postMessage(
            channel=channel_id, thread_ts=thread_ts, blocks=feedback_blocks
        )
    except Exception as e:
        logger.warning(f"Failed to post feedback buttons after streaming fallback: {e}")


def _turn_footer(channel_id: str, thread_ts: str, turn_started: float) -> str:
    """The small line under a Slack reply: how long the turn took, or — if a
    background job is still running in this thread — that more is coming."""
    try:
        from agent.background_jobs_store import has_pending_jobs
        if has_pending_jobs(channel_id, thread_ts):
            return "_working in the background, I'll post here when it's done_"
    except Exception:
        pass
    elapsed = time.perf_counter() - turn_started
    if elapsed >= 60:
        return f"_done in {int(elapsed // 60)}m {int(elapsed % 60)}s_"
    return f"_done in {elapsed:.1f}s_"


def _reply_tip(user_id: str, *, tips: bool, quiet: bool, scheduled_task_id: str, on_behalf_of: str) -> str:
    """The usage tip under a reply (agent.usage_tips): only on a turn a person started
    themselves, never on an automated, scheduled or trigger wake turn."""
    from agent.background_jobs_poller import AUTOMATED_USER_ID

    if not tips or quiet or scheduled_task_id or on_behalf_of or user_id in ("", AUTOMATED_USER_ID):
        return ""
    from agent.usage_tips import tip_text

    return tip_text(user_id)


def _post_debug_report(conv_surface, debug_timer, logger) -> None:
    """[!DEBUG]'s timing breakdown, posted in the same thread (agent.debug_timing)."""
    try:
        conv_surface.post_text(debug_timer.format_report())
    except Exception:
        logger.exception("Failed to post [!DEBUG] timing report")


def cut_off_note(result) -> str:
    """A note for a final reply the model stopped writing because it hit its output limit,
    so a cut-off answer is never passed off as complete."""
    response = getattr(result, "response", None)
    if getattr(response, "finish_reason", None) != "length":
        return ""
    return ("\n\n_This reply hit the model's output limit and was cut off here. "
            "Say \"continue\" for the rest._")


def _trace_style(user_id: str) -> str:
    try:
        from agent.user_prefs import trace_style
        return trace_style(user_id)
    except Exception:
        return "detailed"


def _drop_reply_if_stopped(result, deps):
    """A !stop that came in after the model's last step, while it wrote its reply, used to
    be ignored: the reply was posted anyway (seen 2026-11-29). The turn now ends stopped,
    and the unposted reply is left out of the thread's history, so coolton doesn't later
    refer to an answer nobody saw."""
    from agent.agent import _SkipResult
    from agent.stop_store import stop_requested_for

    if deps.should_skip or not stop_requested_for(deps.channel_id, deps.thread_ts, deps.run_started_at):
        return result
    from pydantic_ai.messages import ModelResponse

    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    messages = list(result.all_messages())
    # A reply given through an output tool (text_only_response) ends with the run's own
    # "Final result processed." return after the response that carries it: drop both.
    if messages and isinstance(messages[-1], ModelRequest) and messages[-1].parts \
            and all(isinstance(p, ToolReturnPart) for p in messages[-1].parts):
        messages.pop()
    if messages and isinstance(messages[-1], ModelResponse):
        messages.pop()
    deps.should_skip = True
    deps.halt_reason = "!stop requested"
    return _SkipResult(messages)


def run_agent_turn(
    *,
    client: WebClient,
    logger: Logger,
    channel_id: str,
    thread_ts: str,
    message_ts: str,
    user_id: str,
    user_token: str | None,
    text: str,
    history,
    images: list[dict] | None = None,
    say_stream: SayStream | None = None,
    say: Say | None = None,
    surface: object | None = None,
    on_behalf_of: str = "",
    resume_messages: list | None = None,
    quiet: bool = False,
    scheduled_task_id: str = "",
    tips: bool = True,
    maintenance: bool = False,
    steered_by: str = "",
    reserved_at: float | None = None,
    _stranded_recursion_depth: int = 0,
) -> str:
    """Run one agent turn: status → plan message → run → stream → history → kevinton.

    Exceptions are reported to the thread (mirroring the old per-handler
    error handling) and never propagate. Returns how the turn ended, for callers
    that care (agent.scheduler counts a scheduled task's failures and shows the
    last run): "ok", "skipped" (skip() threw the turn away), "stopped" (!stop),
    "refused" (banned), "busy" (another turn is already running in the thread: this one's
    text was queued for it as steering, except a scheduled task's, which skips the run),
    "over_budget" (the person's daily budget ran out, not a fault),
    "unavailable" (no AI model answered: an outage, not the request's fault) or
    "error:<what the thread was told>" (a bad directive, or the turn failed).

    Slack callers pass `say_stream`/`say` (Bolt's own response helpers) and leave
    `surface` unset — a SlackSurface is built lazily from `client`/`channel_id`/
    `thread_ts`/`message_ts` the first time something needs it (see
    agent.surface.get_surface). Non-Slack callers (the web UI) pass an explicit
    `surface` and no `say_stream`/`say`; everything downstream — steering, !stop,
    kevinton, history compaction — is the exact same pipeline either way.

    `on_behalf_of` is set for automated turns (user_id "AUTOMATED"): the person
    who started the background job / wait that woke this conversation up, so
    anything the turn posts is credited to them (agent.attribution).

    `quiet` (a quiet scheduled task) posts no plan block and sets no thread status,
    so a run that ends in skip() leaves nothing behind. `scheduled_task_id` is the
    scheduled task this run belongs to (complete_scheduled_task_tool).

    `tips` False leaves the usage tip off the reply (_reply_tip says which turns get one).

    `steered_by` is someone other than the requester whose words `text` carries (a channel
    watch's matched message): the turn starts as one their message was folded into, so it
    has no admin rights and no personal MCP tools (agent.turn_guard).
    `reserved_at` is the reservation a message handler took for this thread when it
    decided to answer (listeners.events.shared.steer_or_reserve); it is this run's start.
    """
    from agent.ban_store import is_banned
    if is_banned(user_id) or (on_behalf_of and is_banned(on_behalf_of)):
        # The single choke point both Slack and the web UI funnel through, so
        # a ban applies everywhere at once rather than needing a check per
        # surface. No plan block, no active_runs tracking — this never starts
        # a real turn at all.
        refusal = "you're banned from using coolton."
        if say:
            say(text=refusal, thread_ts=thread_ts)
        elif surface is not None:
            surface.post_error(refusal)
        return "refused"

    # Slack callers either pass an explicit SlackSurface or nothing (the lazy
    # default is also a SlackSurface); a non-Slack caller always passes its own
    # surface explicitly. Decided once, up front, so both the try body and the
    # finally block (thread_status is Slack-only) agree on it.
    is_slack = surface is None or getattr(surface, "name", "slack") == "slack"

    deps = None
    outcome = "ok"
    from agent.active_runs import mark_run_finished, mark_run_started, start_unless_active
    from agent.background_jobs_poller import AUTOMATED_USER_ID
    from agent.inflight_runs import record_finished as _record_inflight_finished, record_start as _record_inflight_start
    turn_started = time.perf_counter()
    def _steer_into_running_turn():
        if scheduled_task_id:
            return  # like agent.scheduler's own check: this run is skipped
        from agent.steering_store import queue_steering_message
        if user_id == AUTOMATED_USER_ID:
            queue_steering_message(channel_id, thread_ts, text, "", "", owner=on_behalf_of, steered_by=steered_by)
        else:
            queue_steering_message(channel_id, thread_ts, text, user_id, message_ts)

    if reserved_at is not None:
        run_started_at = reserved_at
        mark_run_started(channel_id, thread_ts, run_started_at)
    elif is_slack or _stranded_recursion_depth:
        # Callers that checked is_run_active earlier (the scheduler, job and subagent
        # wakes, PR watch, a stranded message's turn, on the web too: web.runner may have
        # queued a turn since the last one ended) can lose a race with a turn that started
        # since: claim the thread in one step, and steer into that turn otherwise.
        run_started_at = time.time()
        if not start_unless_active(channel_id, thread_ts, run_started_at, _steer_into_running_turn):
            logger.info(f"A turn is already running in {channel_id}/{thread_ts}; not starting another")
            return "busy"
    else:
        run_started_at = time.time()
        mark_run_started(channel_id, thread_ts, run_started_at)
    _record_inflight_start(
        channel_id, thread_ts, message_ts=message_ts, user_id=user_id, text=text, is_slack=is_slack,
        on_behalf_of=on_behalf_of, quiet=quiet, scheduled_task_id=scheduled_task_id, tips=tips,
        steered_by=steered_by,
    )
    try:
        # What's stored now (before setup's Slack calls), so the save at the end keeps what
        # others write meanwhile (a huddle's transcript, its notes canvas id) instead of
        # overwriting it.
        stored_at_start = conversation_store.get_history(channel_id, thread_ts)
        from agent.debug_timing import TurnTimer, extract_debug_directive
        from listeners.events.shared import strip_dont_flag
        text = strip_dont_flag(text)
        debug, fast, tag_filter, tag_error = False, False, None, None
        # Directives are a person's own: an automated wake's prompt is coolton's, and quotes
        # what others wrote (a watched message, PR comments, job output), so it has none.
        if user_id != AUTOMATED_USER_ID:
            text, debug = extract_debug_directive(text)
            from agent.fast_mode import extract_fast_directive
            text, fast = extract_fast_directive(text)
            from agent.provider_config import extract_tag_directive
            text, tag_filter, tag_error = extract_tag_directive(text, user_id)
        debug_timer = TurnTimer() if debug else None
        if tag_error:
            if say:
                say(text=tag_error, thread_ts=thread_ts)
            elif surface is not None:
                surface.post_error(tag_error)
            return f"error:{tag_error}"

        if is_slack:
            # Warn the thread if HCAI (coolton's primary provider) is about to
            # fall back to a much worse model — see agent.hcai_status. Runs on
            # its own background thread so a slow status endpoint never delays
            # this turn.
            from agent.hcai_status import check_and_warn_async
            check_and_warn_async(client, channel_id, thread_ts, run_started_at)

        # The weekly maintenance run's own tools (agent.maintenance): its run, and the
        # maintainer's later turns in its thread, never anyone else's.
        from agent.maintenance import maintenance_turn
        maintenance = maintenance or maintenance_turn(channel_id, thread_ts, user_id, on_behalf_of)

        deps = AgentDeps(
            maintenance=maintenance,
            client=client,
            user_id=user_id,
            channel_id=channel_id,
            thread_ts=thread_ts,
            message_ts=message_ts,
            user_token=user_token,
            on_behalf_of=on_behalf_of,
            quiet=quiet,
            scheduled_task_id=scheduled_task_id,
            provider_tag_filter=tag_filter,
            surface=surface,
            # A web turn gets the web system prompt and CURRENT CONTEXT, not Slack's
            # (which would look up a Slack channel called "web").
            platform=None if is_slack else WebPlatform(client),
            debug_timer=debug_timer,
            fast=fast,
            # The turn's start, shared with run_agent: stop requests and the per-turn
            # HCAI notice (agent.hcai_status) both key on it.
            run_started_at=run_started_at,
            trace_style=_trace_style(on_behalf_of or user_id),
        )
        if maintenance:
            # It reads feedback and conversation logs anyone could have written, so it acts
            # with none of the maintainer's admin rights or personal MCP tools, and its skill
            # changes wait for review (agent.turn_guard, agent.skill_review).
            from agent.turn_guard import guard_of
            guard_of(deps).no_requester = "the maintenance run"
            deps.skill_review_required = True
            deps.skill_review_source = "the maintenance run"
        if steered_by:
            from agent.turn_guard import guard_of
            guard_of(deps).steered_by_other = steered_by
        # Jev decides which deferred tools this turn needs, in the background
        # while the rest of setup runs; run_agent collects it (agent.tool_preload).
        from agent.tool_preload import start_preload
        deps.tool_preload = None if resume_messages else start_preload(text, history)
        conv_surface = _surface(deps)

        from agent.plan_block import (
            send_plan_message,
            finalize_plan_message,
            complete_plan_message,
            delete_plan_message,
            set_plan_error,
        )
        # The Slack "plan/thinking" block is Slack-specific (a chat_update'd rich
        # block); a non-Slack surface shows its own live progress through
        # conv_surface.build_hooks() instead (wired into run_agent via
        # deps.surface), so there's no plan_ts to manage here.
        plan_ts = send_plan_message(deps) if is_slack and not quiet else None
        deps.plan_ts = plan_ts
        # The thread's Slack agent session goes `processing` (loading UI + stop button)
        # only once the thread has a reply in it: on a thread that's just its root
        # message, Slack's stop button is too easy to hit by accident. This message
        # being a reply means the thread already has one; otherwise it's the plan
        # message just posted, and with no plan message there's no status this turn.
        if is_slack and not quiet and (plan_ts or message_ts != thread_ts):
            thread_status.start(client, channel_id, thread_ts, request_text=text)

        if debug_timer:
            debug_timer.record("phase", "setup (before the model started)", debug_timer.started_at, time.perf_counter())
        run_started = time.perf_counter()
        try:
            result = run_agent(text, deps, message_history=history, images=images, resume_from=resume_messages)
        finally:
            if debug_timer:
                debug_timer.record("phase", "agent run", run_started, time.perf_counter())
        post_started = time.perf_counter()
        result = _drop_reply_if_stopped(result, deps)

        if deps.should_skip:
            outcome = "stopped" if "!stop" in deps.halt_reason else ("ok" if deps.skip_preserve else "skipped")
            from agent import loop_check

            if deps.halt_reason.startswith(loop_check.HALT_PREFIX):
                # Stopped for going in circles: keep the plan, end it as an error, say why.
                outcome = "loop"
                set_plan_error(deps, "stopped: going in circles")
                if say:
                    say(text=loop_check.halt_text(deps.halt_reason), thread_ts=thread_ts)
                elif surface is not None:
                    surface.post_error(loop_check.halt_text(deps.halt_reason))
            elif "!stop" in deps.halt_reason:
                # Keep the plan/thinking block and end it in an error state so
                # the user can see the turn was stopped — don't delete it.
                set_plan_error(deps, "coolton has been manually stopped")
            elif deps.skip_preserve:
                # skip(preserve=True) — real work happened this turn (a
                # background job started, a status update sent) before
                # deciding not to send a final reply. Keep the plan/thinking
                # block showing what actually happened instead of deleting
                # it as if the turn never occurred.
                if plan_ts:
                    complete_plan_message(deps)
            elif plan_ts:
                delete_plan_message(deps)
        else:
            outcome = "ok"
            finalize_plan_message(deps, result.output)

            output = _redact(result.output, context="final response") + cut_off_note(result)
            if is_slack:
                feedback_blocks = build_feedback_blocks(
                    _turn_footer(channel_id, thread_ts, turn_started),
                    tip=_reply_tip(user_id, tips=tips, quiet=quiet, scheduled_task_id=scheduled_task_id,
                                   on_behalf_of=on_behalf_of),
                )
                if not thread_ts:
                    # A code channel's channel-level conversation (thread_ts=""
                    # — see agent.code_channel_store): stream at the top level,
                    # which Slack allows in code channels (Bolt's say_stream
                    # insists on a thread), else post it directly.
                    if len(output) > MARKDOWN_LIMIT or not _stream_top_level(
                        client, logger, channel_id, user_id, output, feedback_blocks,
                    ):
                        _post_fallback_response(
                            client=client,
                            logger=logger,
                            channel_id=channel_id,
                            thread_ts=thread_ts,
                            output=output,
                            feedback_blocks=feedback_blocks,
                        )
                elif len(output) > MARKDOWN_LIMIT:
                    # Too long for one message: a stream of it fails with msg_too_long.
                    _post_fallback_response(
                        client=client,
                        logger=logger,
                        channel_id=channel_id,
                        thread_ts=thread_ts,
                        output=output,
                        feedback_blocks=feedback_blocks,
                    )
                else:
                    # Stream response in thread with feedback buttons. If streaming fails,
                    # fall back to regular chat.postMessage.
                    try:
                        streamer = say_stream()
                        streamer.append(markdown_text=output)
                        streamer.stop(blocks=feedback_blocks)
                    except Exception as e:
                        logger.warning(f"Streaming response failed ({e}); falling back to chat.postMessage")
                        _post_fallback_response(
                            client=client,
                            logger=logger,
                            channel_id=channel_id,
                            thread_ts=thread_ts,
                            output=output,
                            feedback_blocks=feedback_blocks,
                        )
            else:
                conv_surface.post_final(output)
            complete_plan_message(deps)
            if is_slack:
                # An edit to the message just answered can offer a re-answer (listeners.events.edits).
                from agent import answered_messages
                answered_messages.record(channel_id, message_ts, thread_ts, user_id)

        conv_surface.finish_turn(deps)
        # The reply is out: a restart from here on must not answer the message again
        # (resume_orphaned_runs). The finally below clears it too, for the other ways out.
        _record_inflight_finished(channel_id, thread_ts)
        if debug_timer:
            debug_timer.record("phase", "posting the reply", post_started, time.perf_counter())
        history_started = time.perf_counter()

        # Store conversation history, turning older messages into observations first
        # once the thread has run long (see agent/observational_memory.py).
        all_messages = result.all_messages()
        kept_messages = all_messages
        if is_slack and not channel_id.startswith("D"):
            # Others in the thread read this history in their own turns.
            from agent.turn_guard import kept_from_others
            kept_messages = kept_from_others(all_messages, deps)
        try:
            from agent.observational_memory import maybe_observe
            stored_messages = maybe_observe(kept_messages, deps)
        except Exception:
            logger.exception("Observational memory failed; storing full history")
            stored_messages = kept_messages
        conversation_store.set_history(channel_id, thread_ts, stored_messages, last_seen_ts=message_ts,
                                       started_from=stored_at_start)
        try:
            conversation_trace_store.write_from_slack(
                client, channel_id, thread_ts, all_messages
            )
        except Exception:
            logger.exception("Failed to persist conversation training log")

        if debug_timer:
            debug_timer.record("phase", "saving history", history_started, time.perf_counter())
            _post_debug_report(conv_surface, debug_timer, logger)

        # kevinton: silent background skill-capture agent (runs after every turn but a
        # maintenance one, whose trace is private feedback and conversation logs)
        if not deps.should_skip and not maintenance:
            from agent.kevinton import spawn_kevinton

            spawn_kevinton(text, result.all_messages(), channel_id, thread_ts, deps)

    except Exception as e:
        logger.exception(f"Failed to handle message: {e}")
        from agent import turn_errors

        error_text = turn_errors.user_text(e)
        from agent.usage_budget import OverBudget
        if isinstance(e, OverBudget):
            outcome = "over_budget"
        elif turn_errors.ALL_FAILED in str(e):
            outcome = "unavailable"
        else:
            outcome = f"error:{error_text}"
        turn_errors.report(e, channel_id, thread_ts)
        try:
            if deps is not None:
                from agent.plan_block import set_plan_error
                set_plan_error(deps, error_text.removeprefix(":warning: "))
        except Exception:
            pass
        if deps is not None and getattr(deps, "debug_timer", None) is not None:
            _post_debug_report(_surface(deps), deps.debug_timer, logger)
        if say:
            say(text=error_text, thread_ts=thread_ts)
        elif surface is not None:
            surface.post_error(error_text)
    finally:
        # Whatever happened, this thread is no longer "actively running" —
        # any message.py/app_mentioned.py check from here on should start a
        # fresh turn rather than queuing as a steer for a run that's over.
        mark_run_finished(channel_id, thread_ts, run_started_at)
        _record_inflight_finished(channel_id, thread_ts)
        if is_slack:
            thread_status.stop(channel_id, thread_ts)

        # A message can land in the steering queue for a run that's about to end
        # without ever getting the chance to fold it into a live tool result — most
        # commonly the !stop race (stop_requested_for is only checked at the next
        # before_tool_execute call, so a message sent right after !stop can still be
        # queued here for the run that's already dying) but also just a message
        # arriving in the last moment before the run's own final response. Simply
        # discarding it here (the old behavior) silently drops it — the thread then
        # looks like it stopped answering anything at all. Drain and actually answer
        # it with a fresh turn instead, each sender's messages in their own turn.
        _answer_stranded(
            client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts, say=say,
            say_stream=say_stream, surface=surface, user_token=user_token,
            owner=on_behalf_of or ("" if user_id == AUTOMATED_USER_ID else user_id),
            since=run_started_at, depth=_stranded_recursion_depth,
        )
    return outcome


def _answer_stranded(*, client, logger, channel_id: str, thread_ts: str, say, say_stream, surface,
                     user_token, owner: str, since: float, depth: int) -> None:
    """Give what's left in the thread's steering queue a turn: the first sender's messages
    (one turn's worth); that turn's own end picks up the rest the same way. `owner` is the
    person the ending turn was for, the fallback owner of a system note that names none.

    Not what was queued before a !stop sent since `since` (when the ending turn, or the
    reservation for one, started): the stop was meant for it too, whether it halted the
    run, came while the reply was being saved, or came before a held turn ever started.
    A person's messages are first given to private_hooks.hold_turn, like any message that
    would start a turn (steering skips it only because it joins a turn already going). A
    system note (a job, wait or subagent ending; user_id "") runs as an automated turn for
    its owner, as agent.background_jobs_poller's wake does, and is dropped with no owner."""
    from agent.background_jobs_poller import AUTOMATED_USER_ID
    from agent.steering_store import clear_steering_messages, drop_queued_before, take_next_sender_messages
    from agent.stop_store import stopped_at

    stop_time = stopped_at(channel_id, thread_ts)
    if stop_time is not None and stop_time > since:
        if (dropped := drop_queued_before(channel_id, thread_ts, stop_time)):
            logger.info("Dropped %d message(s) queued before the !stop in %s/%s", dropped, channel_id, thread_ts)
    is_slack = surface is None or getattr(surface, "name", "slack") == "slack"
    while stranded := take_next_sender_messages(channel_id, thread_ts):
        if depth >= _MAX_STRANDED_RECURSION_DEPTH:
            # Give up recursing rather than risk an unbounded stack — this
            # should never actually happen (it would take that many turns
            # each stranding another message in the narrow window between
            # this turn ending and the queue being drained), but dropping
            # what's left is still better than a crash, and it's logged so a
            # real pathological case is visible.
            clear_steering_messages(channel_id, thread_ts)
            logger.error(
                "Stranded-steering recursion hit its depth limit (%d) in %s/%s; "
                "dropping the rest of the queue instead of recursing further.",
                _MAX_STRANDED_RECURSION_DEPTH, channel_id, thread_ts,
            )
            return
        last = stranded[-1]
        text = "\n\n".join(m["text"] for m in stranded)
        message_ts = last["message_ts"] or thread_ts
        user_id, on_behalf_of = last["user_id"], ""
        if not user_id:
            on_behalf_of = last.get("owner") or owner
            if not on_behalf_of:
                logger.warning("Dropping a stranded system note with no owner in %s/%s", channel_id, thread_ts)
                continue
            user_id = AUTOMATED_USER_ID
        elif is_slack:
            from listeners.events.shared import held_by_private_hooks
            event = {"type": "message", "user": user_id, "text": text, "ts": message_ts,
                     "channel": channel_id, "thread_ts": thread_ts}
            if held_by_private_hooks(client, event, channel_id, thread_ts):
                continue
        run_agent_turn(
            client=client,
            say_stream=say_stream,
            say=say,
            surface=surface,
            logger=logger,
            channel_id=channel_id,
            thread_ts=thread_ts,
            message_ts=message_ts,
            user_id=user_id,
            on_behalf_of=on_behalf_of,
            user_token=user_token,
            text=text,
            history=conversation_store.get_history(channel_id, thread_ts),
            steered_by=last.get("steered_by", "") if on_behalf_of else "",
            _stranded_recursion_depth=depth + 1,
        )
        return


def release_reservation(*, client, logger, channel_id: str, thread_ts: str, reserved_at: float,
                        say=None, say_stream=None, user_token=None) -> None:
    """For a handler that reserved the thread (shared.steer_or_reserve): free it once the
    handler is done. A no-op when run_agent_turn ran (it frees the thread itself); when it
    didn't (private_hooks held the message, or a failure before it), whatever was steered
    into the reservation meanwhile gets its turn, as at the end of a run."""
    from agent.active_runs import mark_run_finished

    if mark_run_finished(channel_id, thread_ts, reserved_at):
        _answer_stranded(client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts, say=say,
                         say_stream=say_stream, surface=None, user_token=user_token, owner="",
                         since=reserved_at, depth=0)


_RESUME_NOTICE = "_coolton restarted mid-response, picking up where it left off..._"


def resume_orphaned_runs(client: WebClient, logger: Logger) -> set[str]:
    """Re-run any turn that was still in flight when the process last died.

    `systemctl restart` (SIGTERM's default disposition) kills the process
    immediately — no `finally` block runs, so a run_agent_turn call that
    never reached its own `finally` (agent.inflight_runs.record_finished)
    left a record behind. Call once at startup, before handling new events;
    each resume runs on its own background thread so this never blocks
    startup, and a slow/stuck resume can't block another one.

    Returns the set of web conversation ids being resumed — the caller
    (app.py) must hand this to web.conversation_log.set_resuming_conversation_ids
    BEFORE starting the web server, so its own startup repair
    (repair_orphaned_turns) never races this function and marks a
    being-resumed conversation as errored out instead.
    """
    import threading

    from agent.inflight_runs import load_checkpoint, pop_all

    resumed_web_ids: set[str] = set()
    orphaned = pop_all()
    for entry in orphaned:
        channel_id = entry["channel_id"]
        thread_ts = entry["thread_ts"]
        message_ts = entry["message_ts"]
        user_id = entry["user_id"]
        text = entry["text"]
        is_slack = entry["is_slack"]
        on_behalf_of = entry.get("on_behalf_of", "")
        # A quiet scheduled run, or one that had no usage tip, resumes the same way.
        resume_kwargs = {"quiet": bool(entry.get("quiet")), "scheduled_task_id": entry.get("scheduled_task_id", ""),
                         "tips": entry.get("tips", True), "steered_by": entry.get("steered_by", "")}
        # Where the turn had got to (agent.inflight_runs): continue from there rather than
        # redoing the work. No checkpoint means it died before its first model request.
        checkpoint = load_checkpoint(channel_id, thread_ts)
        logger.warning("Resuming a turn orphaned by a restart: %s/%s (%s)", channel_id, thread_ts,
                       f"from a {len(checkpoint)}-message checkpoint" if checkpoint else "from the start")

        if is_slack:

            def _resume(channel_id=channel_id, thread_ts=thread_ts, message_ts=message_ts, user_id=user_id, text=text,
                        checkpoint=checkpoint, on_behalf_of=on_behalf_of, resume_kwargs=resume_kwargs):
                from slack_bolt import Say, SayStream

                from agent.rfc_tags import member_error
                # Tagged no-agents-as-members (RFC 2i) while coolton was down: it takes no
                # action there (rfc_tags.poll_memberships leaves the channel).
                if member_error(channel_id):
                    logger.warning("Resume: not resuming %s/%s: tagged no-agents-as-members", channel_id, thread_ts)
                    return
                # A quiet run posts nothing unless it has something to report, a notice included.
                if not resume_kwargs["quiet"]:
                    try:
                        client.chat_postMessage(channel=channel_id, thread_ts=thread_ts or None, text=_RESUME_NOTICE)
                    except Exception:
                        logger.exception("Resume: failed to post the restart notice to %s/%s", channel_id, thread_ts)
                run_agent_turn(
                    client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
                    message_ts=message_ts, user_id=user_id, user_token=None, text=text,
                    history=conversation_store.get_history(channel_id, thread_ts),
                    on_behalf_of=on_behalf_of, resume_messages=checkpoint,
                    # How a refusal, an error or the reply reaches the thread, as for a scheduled run.
                    say=Say(client=client, channel=channel_id, thread_ts=thread_ts or None),
                    say_stream=SayStream(client=client, channel=channel_id, thread_ts=thread_ts or None),
                    **resume_kwargs,
                )

            threading.Thread(target=_resume, daemon=True, name="resume-orphaned-turn").start()
        else:
            try:
                message_seq = int(message_ts)
            except (TypeError, ValueError):
                logger.error(
                    "Resume: skipping web conversation %s — bad message_ts %r", thread_ts, message_ts,
                )
                continue

            resumed_web_ids.add(thread_ts)

            def _resume_web(conversation_id=thread_ts, user_id=user_id, text=text, message_seq=message_seq,
                            checkpoint=checkpoint, on_behalf_of=on_behalf_of, resume_kwargs=resume_kwargs):
                from web import conversation_log as log
                from web.runner import resume_turn

                try:
                    if not resume_kwargs["quiet"]:  # a quiet run shows nothing unless it reports
                        log.append_event(conversation_id, {
                            "type": "agent_message", "variant": "final", "text": _RESUME_NOTICE,
                        })
                except Exception:
                    logger.exception("Resume: failed to log the restart notice for conversation %s", conversation_id)
                resume_turn(conversation_id, user_id, text, message_seq, on_behalf_of=on_behalf_of,
                            resume_messages=checkpoint, steered_by=resume_kwargs["steered_by"],
                            quiet=resume_kwargs["quiet"], scheduled_task_id=resume_kwargs["scheduled_task_id"])

            threading.Thread(target=_resume_web, daemon=True, name="resume-orphaned-turn").start()

    return resumed_web_ids
