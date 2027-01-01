"""Runs web UI turns on a background thread pool, decoupled from any HTTP
connection — the point of coolton being able to keep working after someone
closes the tab. Reuses the exact same turn pipeline Slack uses
(listeners.events.turn.run_agent_turn) and the exact same active-run/steering
mechanism (agent.active_runs / agent.steering_store), just triggered by a REST
POST instead of a Slack event — see listeners/events/message.py for the Slack
side of this same logic.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from slack_sdk import WebClient

from agent.active_runs import is_run_active, mark_run_finished, mark_run_started
from agent.steering_store import queue_steering_message
from agent.surfaces.web import WebSurface
from thread_context import conversation_store

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="web-turn")
_bot_client: WebClient | None = None
_submit_lock = threading.RLock()
# conversation_id -> the active_runs mark _submit_turn set for its queued turn.
_queued_marks: dict[str, float] = {}

# Web conversations share the Slack-shaped thread stores (active_runs,
# steering_store, conversation_store, sandboxes...) under this fixed
# channel_id — Slack channel ids always start with C/D/G, so "web" can never
# collide with a real one.
WEB_CHANNEL_ID = "web"


def _client() -> WebClient:
    global _bot_client
    if _bot_client is None:
        _bot_client = WebClient(token=os.environ.get("SLACK_BOT_TOKEN", ""))
    return _bot_client


def attachments_note(attachments: list[dict]) -> str:
    """" [attachments: a.pdf, b.png]" for a web message's files ("" if none), so the model
    knows they're there even when it hasn't opened them, and how to (images it also sees)."""
    names = [a.get("name") or a.get("id") or "file" for a in attachments or [] if isinstance(a, dict)]
    if not names:
        return ""
    return f" [attachments: {', '.join(names)}; not opened: download_attachments_to_sandbox]"


def submit_message(conversation_id: str, user_id: str, text: str, attachments: list[dict] | None = None) -> None:
    """Record the message and either fold it into the run already in flight
    (steering — same rule Slack follows: don't race a second turn alongside a
    live one) or start a fresh turn on the executor."""
    from agent.ban_store import is_banned
    from web import conversation_log as log

    attachments = attachments or []
    user_event = log.append_event(conversation_id, {
        "type": "user_message", "text": text, "user_id": user_id, "attachments": attachments,
    })

    # A banned user's message is recorded (so it isn't silently swallowed —
    # the person can see they sent it) but never starts or steers a turn, on
    # Slack or here. Checked here, before the steering branch below, because
    # listeners.events.turn.run_agent_turn's own is_banned() check (the other
    # half of this fix) only guards a fresh turn — a message folded into an
    # already-running one via queue_steering_message never reaches it.
    if is_banned(user_id):
        log.append_event(conversation_id, {
            "type": "turn_end", "state": "error", "reason": "you're banned from using coolton.",
        })
        return

    # message.py/app_mentioned.py gate every Slack turn on policy consent
    # (agent.policy_consent.ensure_consent) before it ever reaches
    # run_agent_turn — nothing on this path called it, so any Hack Club Auth
    # account could drive the full toolset (sandbox execution, the GitHub PAT
    # proxy, slack_api_call as SLACK_USER_TOKEN) without ever giving the
    # consent Slack requires first. ensure_consent itself needs a Slack `say`
    # to post interactive opt-in buttons into, which the web surface has none
    # of — check the cheap, file-backed has_consent() directly and ask with the
    # same prompt Slack shows (agent.policy_consent.build_opt_in_blocks): the web UI
    # draws it as a card whose buttons opt in through /api/settings/policy.
    from agent.policy_consent import POLICY_URL, has_consent
    if not has_consent(user_id):
        log.append_event(conversation_id, {
            "type": "policy_prompt", "url": POLICY_URL,
            "text": (f"before using Coolton, you need to opt in to the [Coolton policy]({POLICY_URL}). "
                     "you can join the `#coolton` channel or opt in without joining it."),
        })
        log.append_event(conversation_id, {"type": "turn_end", "state": "error", "reason": "no policy consent"})
        return

    # Name the conversation after the message that opened it, so the sidebar
    # isn't a column of identical placeholders. Only ever fills a blank name —
    # a title the user set by hand, or one already derived, is never overwritten.
    meta = log.get_conversation_meta(conversation_id) or {}
    if not (meta.get("title") or "").strip():
        title = log.title_from_message(text)
        if title:
            log.set_title(conversation_id, title)

    # Checked and marked under one lock, so two messages landing together can't
    # both see the conversation idle and each start a turn.
    model_text = text + attachments_note(attachments)
    with _submit_lock:
        steer = is_run_active(WEB_CHANNEL_ID, conversation_id)
        if steer:
            logger.info("Steering: queuing message into active web run %s", conversation_id)
            queue_steering_message(WEB_CHANNEL_ID, conversation_id, model_text, user_id, str(user_event["seq"]))
        else:
            _submit_turn(conversation_id, user_id, model_text, user_event["seq"], attachments)
    if steer:
        log.append_event(conversation_id, {
            "type": "reaction", "op": "add", "emoji": "white_check_mark", "target_seq": user_event["seq"],
        })


def _submit_turn(conversation_id: str, *args, **kwargs) -> None:
    """Queue a turn on the executor and mark the conversation active right away.

    run_agent_turn only marks the run started once a worker picks it up, so with
    every worker busy a queued conversation looked idle and each new message
    queued another full turn, which later ran alongside the first on the same
    history. Marking it here makes those messages steer into the queued turn;
    run_agent_turn's own mark replaces this one, and _run_turn clears it if the
    turn never got that far."""
    with _submit_lock:
        queued_at = time.time()
        mark_run_started(WEB_CHANNEL_ID, conversation_id, queued_at)
        _queued_marks[conversation_id] = queued_at
        try:
            _executor.submit(_run_turn, conversation_id, *args, **kwargs)
        except Exception:
            _queued_marks.pop(conversation_id, None)
            mark_run_finished(WEB_CHANNEL_ID, conversation_id, queued_at)
            raise


def resume_turn(conversation_id: str, user_id: str, text: str, message_seq: int,
                on_behalf_of: str = "", resume_messages: list | None = None, steered_by: str = "",
                quiet: bool = False, scheduled_task_id: str = "") -> None:
    """Re-run a turn that was still in flight when the process died mid-turn
    (see agent.inflight_runs / listeners.events.turn.resume_orphaned_runs).

    Unlike submit_message, this does NOT append a new user_message event —
    the original one (at `message_seq`) is already in the log from before the
    crash; re-appending it would duplicate the user's message in the
    conversation. Also skips the is_run_active/steering check submit_message
    does: this only ever runs once, right at startup, before anything else
    could have started a run for this conversation.
    """
    _submit_turn(conversation_id, user_id, text, message_seq, [],
                 on_behalf_of=on_behalf_of, resume_messages=resume_messages, steered_by=steered_by,
                 quiet=quiet, scheduled_task_id=scheduled_task_id)


def wake_conversation(
    conversation_id: str, user_id: str, banner_text: str, prompt_text: str, owner_id: str = "",
    steered_by: str = "",
) -> None:
    """Start a fresh turn triggered by something other than a real user message
    (currently: a background job finishing while nothing was active — see
    agent.background_jobs_poller) instead of a POST to
    /api/conversations/{id}/messages.

    Only called when is_run_active(WEB_CHANNEL_ID, conversation_id) is already
    known False — same "don't race a live run" rule submit_message follows,
    just decided by the caller since it already checked for its own reasons.
    `owner_id` is who started the job/wait — see run_agent_turn's on_behalf_of, and
    `steered_by` its steered_by.
    """
    from web import conversation_log as log

    # Every wake (background jobs, waits, subagents, triggers) ends up here. A
    # deleted conversation's log would be re-created and a turn (and sandbox)
    # started that its owner can no longer see or stop.
    if log.get_conversation_meta(conversation_id) is None:
        logger.info("Not waking deleted web conversation %s", conversation_id)
        return

    # The caller's is_run_active check isn't under _submit_lock (and a channel
    # watch makes none), so a message can have queued a turn since: fold the
    # wake into that turn, as the callers do for a live one, rather than queue a
    # second turn on the same history.
    with _submit_lock:
        if is_run_active(WEB_CHANNEL_ID, conversation_id):
            queue_steering_message(WEB_CHANNEL_ID, conversation_id, prompt_text, user_id="", message_ts="",
                                   owner=owner_id, steered_by=steered_by)
            return
        event = log.append_event(conversation_id, {
            "type": "agent_message", "variant": "final", "text": banner_text,
        })
        _submit_turn(conversation_id, user_id, prompt_text, event["seq"], [], owner_id, steered_by=steered_by)


def run_scheduled_turn(
    conversation_id: str, user_id: str, prompt: str, banner_text: str | None, quiet: bool, task_id: str,
) -> str:
    """Run one scheduled task's turn in its web conversation, as its owner, on the
    calling thread (agent.scheduler already runs it on its own executor), and
    return how it ended (run_agent_turn's outcome) so the scheduler can count
    failures. `banner_text` is shown first (a loud task); a quiet task shows
    nothing before the turn and targets the conversation's latest event.

    The caller checks the conversation still exists: appending an event would
    otherwise bring a deleted conversation's log back.
    """
    from web import conversation_log as log

    # Claim the conversation the way _submit_turn does, under the same lock: the
    # scheduler's is_run_active check was made earlier, on another thread.
    with _submit_lock:
        if is_run_active(WEB_CHANNEL_ID, conversation_id):
            return "busy"
        claimed_at = time.time()
        mark_run_started(WEB_CHANNEL_ID, conversation_id, claimed_at)
    try:
        if banner_text:
            seq = log.append_event(conversation_id, {"type": "agent_message", "variant": "final",
                                                     "text": banner_text})["seq"]
        else:
            seq = log.last_seq(conversation_id)
        # _run_turn_body, not _run_turn: _run_turn would take another queued turn's mark.
        return _run_turn_body(conversation_id, user_id, prompt, seq, [], "", None,
                              quiet=quiet, scheduled_task_id=task_id) or "skipped"
    finally:
        # Only still ours if run_agent_turn never replaced it with its own mark.
        mark_run_finished(WEB_CHANNEL_ID, conversation_id, claimed_at)


def _run_turn(
    conversation_id: str, user_id: str, text: str, message_seq: int, attachments: list[dict],
    on_behalf_of: str = "", resume_messages: list | None = None, steered_by: str = "",
    quiet: bool = False, scheduled_task_id: str = "",
) -> str:
    # Taken now, so a turn queued after this one ends keeps its own mark.
    with _submit_lock:
        queued_at = _queued_marks.pop(conversation_id, None)
    try:
        return _run_turn_body(conversation_id, user_id, text, message_seq, attachments, on_behalf_of,
                              resume_messages, steered_by, quiet, scheduled_task_id)
    finally:
        # Still this mark only if run_agent_turn never started (it refused, or
        # something failed before it got that far): mark_run_finished only
        # clears the mark it is given.
        if queued_at is not None:
            mark_run_finished(WEB_CHANNEL_ID, conversation_id, queued_at)


def _run_turn_body(
    conversation_id: str, user_id: str, text: str, message_seq: int, attachments: list[dict],
    on_behalf_of: str, resume_messages: list | None, steered_by: str = "",
    quiet: bool = False, scheduled_task_id: str = "",
) -> str:
    from listeners.events.turn import run_agent_turn
    from web import conversation_log as log
    from web.conversations import ATTACHMENTS_DIR

    if log.get_conversation_meta(conversation_id) is None:
        # Deleted while this turn waited for a worker: running it would re-create
        # the log and a sandbox nobody can see or stop.
        logger.info("Not running a queued turn for deleted web conversation %s", conversation_id)
        return "error:the web conversation was deleted"

    surface = WebSurface(conversation_id, user_id)
    surface.set_target_message(message_seq)
    log.append_event(conversation_id, {"type": "turn_start"})

    images = None
    if attachments:
        image_attachments = [a for a in attachments if (a.get("media_type") or "").startswith("image/")]
        if image_attachments:
            images = []
            for a in image_attachments:
                try:
                    path = os.path.join(ATTACHMENTS_DIR, a["id"])
                    with open(path, "rb") as f:
                        images.append({"data": f.read(), "media_type": a["media_type"], "name": a.get("name", a["id"])})
                except OSError:
                    logger.warning("Attachment %s missing on disk for conversation %s", a.get("id"), conversation_id)

    try:
        return run_agent_turn(
            client=_client(),
            surface=surface,
            logger=logger,
            channel_id=WEB_CHANNEL_ID,
            thread_ts=conversation_id,
            message_ts=str(message_seq),
            user_id=user_id,
            user_token=os.environ.get("SLACK_USER_TOKEN"),
            text=text,
            history=conversation_store.get_history(WEB_CHANNEL_ID, conversation_id),
            images=images,
            on_behalf_of=on_behalf_of,
            resume_messages=resume_messages,
            steered_by=steered_by,
            quiet=quiet,
            scheduled_task_id=scheduled_task_id,
        )
    except Exception as e:
        # run_agent_turn already catches and reports its own errors (via
        # surface.post_error, which ends the turn) — this is a last-resort
        # backstop for something going wrong outside that, so a crash here can
        # never leave the conversation's turn_status stuck on "Working" forever.
        logger.exception("Unhandled error running web turn for conversation %s", conversation_id)
        try:
            surface.post_error("Internal error running this turn.")
        except Exception:
            logger.exception("Failed to report the internal error itself to conversation %s", conversation_id)
        return f"error:{type(e).__name__}"
