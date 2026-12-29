"""Notice a run_background_command job finishing and let the agent react to
it — coolton's equivalent of Claude Code surfacing a background task's
completion instead of making you poll BashOutput yourself.

Runs as a periodic APScheduler job (see agent.scheduler.start_scheduler).
Each tick, for every job agent.background_jobs_store still knows about:
  - still running: nothing to do (checking it is itself sandbox activity,
    which re-arms the keepalive — see sandbox_background.get_job_status).
  - finished: notify. If a turn is already active on that thread, fold it in
    as a steering message (agent.steering_store) exactly the way a real
    mid-run message from a person does. If nothing is active, start a fresh
    turn — the Slack "scheduled task fires" pattern (agent.scheduler) for a
    Slack thread, or web.runner.wake_conversation for a web conversation.
"""

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from slack_sdk import WebClient

logger = logging.getLogger(__name__)

_POLL_TAIL_LINES = 100

# Used as deps.user_id for a fresh wake-up turn instead of the job owner's
# real Slack/web user id — nobody actually sent this turn, and showing the
# owner's real id would make coolton think it's talking to them again (their
# name in the context prompt, their custom instructions applied, etc). The
# real owner id is still used for the is_banned() check before we ever get
# here (see _notify_finished) and for steering, which already passes "".
AUTOMATED_USER_ID = "AUTOMATED"

# A background job nobody has checked on this long is presumed abandoned —
# stop paying to keep its sandbox warm and stop polling it. Long enough for
# a real build/install to finish, short enough that a forgotten `sleep`
# doesn't bill a sandbox forever.
_MAX_JOB_AGE_SECONDS = 2 * 60 * 60

_wake_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bg-job-wake")


def poll_background_jobs() -> None:
    from agent.background_jobs_store import list_jobs

    for job in list_jobs():
        try:
            _poll_one(job)
        except Exception:
            logger.exception("Failed polling background job %s", job.get("job_id"))


def _poll_one(job: dict) -> None:
    from agent.background_jobs_store import unregister_job

    job_id = job["job_id"]
    channel_id = job["channel_id"]
    thread_ts = job["thread_ts"]

    from web.runner import WEB_CHANNEL_ID
    if channel_id == WEB_CHANNEL_ID:
        from web import conversation_log as log
        if log.get_conversation_meta(thread_ts) is None:
            # Its conversation was deleted (and its sandbox killed): checking the
            # job would provision a fresh sandbox just to find it gone.
            logger.info("Background job %s: web conversation %s was deleted; no longer tracking it",
                        job_id, thread_ts)
            unregister_job(job_id)
            return

    from agent.tools.sandbox_background import end_jobs, is_live_turn_job
    if job.get("ends_with_turn") and not is_live_turn_job(job_id):
        # Its run is gone (the process restarted mid-turn), so it should have ended with it.
        logger.info("Background job %s outlived its turn; ending it", job_id)
        unregister_job(job_id)
        end_jobs(channel_id, thread_ts, [job_id])
        return

    if time.time() - job.get("started_at", 0) > _MAX_JOB_AGE_SECONDS:
        logger.warning("Background job %s abandoned after %ds; no longer tracking it", job_id, _MAX_JOB_AGE_SECONDS)
        unregister_job(job_id)
        _notify_abandoned(job)
        return

    from agent.tools.sandbox_background import get_job_status
    result = get_job_status(channel_id, thread_ts, job_id, tail_lines=_POLL_TAIL_LINES)
    if isinstance(result, str):
        # Sandbox connect error or no answer from it: the job stays registered and is
        # checked again next tick.
        logger.info("Background job %s: %s", job_id, result)
        return

    status, output = result
    if status == "LOST":
        _notify_lost(job, output)
    elif status != "RUNNING":
        _notify_finished(job, output)


def _notify_finished(job: dict, output: str) -> None:
    from agent.active_runs import is_run_active
    from agent.ban_store import is_banned
    from agent.steering_store import queue_steering_message

    channel_id = job["channel_id"]
    thread_ts = job["thread_ts"]
    job_id = job["job_id"]
    command = job.get("command", "")
    user_id = job.get("user_id", "")

    # Same rule the ban-bypass fix applies to every other steering/fresh-turn
    # path (listeners.events.message, .app_mentioned, web.runner,
    # agent.scheduler._fire_task): a banned user's job finishing must not
    # steer or start a turn under their identity.
    if user_id and is_banned(user_id):
        logger.info("Background job %s: owner %s is banned; not notifying", job_id, user_id)
        return

    text = (
        f"[SYSTEM: background job `{job_id}` (`{command}`) finished. Last output:]\n\n{output}"
    )

    if is_run_active(channel_id, thread_ts):
        # Same mechanism a real mid-run message from a person uses — the live
        # run picks this up and factors it in on its next tool call (see
        # agent.plan_block._steering_note). user_id is deliberately blank:
        # this isn't a message "from" whoever started the job, and
        # _steering_note would otherwise flag it as being from a different
        # person than the one running the turn. `owner` does that only when the
        # turn isn't theirs: the output is their command's, so it's theirs to steer with.
        queue_steering_message(channel_id, thread_ts, text, user_id="", message_ts="", owner=user_id)
        return

    _wake_executor.submit(_wake, channel_id, thread_ts, user_id, job_id, command, output)


def _shown_command(job: dict) -> str:
    command = job.get("command", "")
    return command if len(command) <= 120 else command[:117] + "..."


def _notify_abandoned(job: dict) -> None:
    """Tell the thread a job outlived _MAX_JOB_AGE_SECONDS: it used to be dropped without a
    word, so whoever was waiting for it never heard. A plain message, not a new turn."""
    shown = _shown_command(job)
    hours = _MAX_JOB_AGE_SECONDS // 3600
    text = (f":hourglass: the background job `{shown}` was still running after {hours} hours, so coolton "
            "stopped watching it, and its sandbox pauses when nothing else is using it, which freezes the job. "
            "ask coolton to check on it or start it again if you still need it.")
    _tell_thread(job, text, f"[SYSTEM: background job `{job['job_id']}` (`{shown}`) "
                            f"ran past {hours} hours and is no longer tracked; it'll freeze when the "
                            "sandbox pauses.]")


def _notify_lost(job: dict, reason: str) -> None:
    """Tell the thread a job vanished with its sandbox. It didn't finish, so it's not
    reported as finished, and it's a plain message, not a new turn."""
    from agent.ban_store import is_banned

    if job.get("user_id") and is_banned(job["user_id"]):
        return
    shown = _shown_command(job)
    text = (f":warning: the background job `{shown}` is gone: {reason[:1].lower()}{reason[1:]} "
            "ask coolton to start it again if you still need it.")
    _tell_thread(job, text, f"[SYSTEM: background job `{job['job_id']}` (`{shown}`) did not finish: {reason}]")


def _tell_thread(job: dict, text: str, steering_text: str) -> None:
    """`steering_text` into the thread's running turn, else `text` posted in the thread."""
    from agent.active_runs import is_run_active
    from agent.steering_store import queue_steering_message

    channel_id, thread_ts = job["channel_id"], job["thread_ts"]
    if is_run_active(channel_id, thread_ts):
        queue_steering_message(channel_id, thread_ts, steering_text, user_id="", message_ts="",
                               owner=job.get("user_id", ""))
        return
    try:
        from web.runner import WEB_CHANNEL_ID
        if channel_id == WEB_CHANNEL_ID:
            from web import conversation_log as log
            log.append_event(thread_ts, {"type": "agent_message", "variant": "final", "text": text})
            return
        from agent.rfc_tags import member_error
        bot_token = os.environ.get("SLACK_BOT_TOKEN")
        if not bot_token or member_error(channel_id):
            return
        WebClient(token=bot_token).chat_postMessage(channel=channel_id, thread_ts=thread_ts or None, text=text)
    except Exception:
        logger.exception("Couldn't tell %s/%s about background job %s", channel_id, thread_ts, job.get("job_id"))


def _wake(channel_id: str, thread_ts: str, user_id: str, job_id: str, command: str, output: str) -> None:
    logger.info("Waking %s/%s for background job %s (owner %s)", channel_id, thread_ts, job_id, user_id)
    # What people see in the thread; the job's details go only into the prompt below.
    banner = ":gear: _a background job finished, coolton is picking this back up_"
    prompt = (
        f"[SYSTEM: your background job `{job_id}` (`{command}`) finished while you "
        f"weren't running a turn. Last output:]\n\n{output}"
    )
    _dispatch_wake(channel_id, thread_ts, AUTOMATED_USER_ID, banner, prompt, owner_id=user_id)


def _dispatch_wake(
    channel_id: str, thread_ts: str, user_id: str, banner: str, prompt: str, owner_id: str = "",
    steered_by: str = "",
) -> None:
    """Post `banner` then run a fresh turn from `prompt` in (channel_id,
    thread_ts), dispatching to the web or Slack runner as appropriate.

    Factored out of _wake so agent.scheduler's one-off `wait` tool can reuse
    the exact same web-vs-Slack dispatch instead of a second copy of it —
    _wake itself only adds the background-job-specific banner/prompt text.

    `owner_id` is whoever started the job/wait — the turn runs as `user_id`
    (AUTOMATED), but anything it posts is credited to the owner.

    `steered_by` is someone else whose words are in `prompt` (a channel watch's matched
    message): the turn starts as one their message was folded into (agent.turn_guard),
    so it has no admin rights or personal tools of the owner's.

    A turn already running there gets the prompt as a system note on its next tool call
    instead (agent.steering_store), the way a finished job's news does: two turns in one
    thread would overwrite each other's history.
    """
    from agent.active_runs import is_run_active
    if is_run_active(channel_id, thread_ts):
        from agent.steering_store import queue_steering_message
        queue_steering_message(channel_id, thread_ts, prompt, user_id="", message_ts="",
                               owner=owner_id, steered_by=steered_by)
        return
    from web.runner import WEB_CHANNEL_ID
    if channel_id == WEB_CHANNEL_ID:
        _wake_web(thread_ts, user_id, banner, prompt, owner_id, steered_by)
    else:
        from agent.rfc_tags import member_error
        if member_error(channel_id):  # RFC 2i no-agents-as-members: coolton doesn't act there
            logger.warning("Not waking coolton in %s: tagged no-agents-as-members", channel_id)
            return
        _wake_slack(channel_id, thread_ts, user_id, banner, prompt, owner_id, steered_by)


def _wake_web(conversation_id: str, user_id: str, banner: str, prompt: str, owner_id: str = "",
              steered_by: str = "") -> None:
    from web.runner import wake_conversation
    try:
        wake_conversation(conversation_id, user_id, banner, prompt, owner_id, steered_by=steered_by)
    except Exception:
        logger.exception("Failed to wake web conversation %s for a finished background job", conversation_id)


def _wake_slack(channel_id: str, thread_ts: str, user_id: str, banner: str, prompt: str, owner_id: str = "",
                steered_by: str = "") -> None:
    from slack_bolt import Say, SayStream

    from listeners.events.turn import run_agent_turn
    from thread_context import conversation_store

    bot_token = os.environ.get("SLACK_BOT_TOKEN")
    if not bot_token:
        logger.error("Background job wake-up: SLACK_BOT_TOKEN not set")
        return
    client = WebClient(token=bot_token)
    try:
        response = client.chat_postMessage(channel=channel_id, text=banner, thread_ts=thread_ts or None)
    except Exception:
        logger.exception("Background job wake-up: failed to post banner to %s", channel_id)
        return

    message_ts: str = str(response["ts"])
    # thread_ts="" is ambiguous here: it means either "no thread — start one
    # at this banner" (the ordinary case) or "a code channel's channel-level
    # conversation" (agent.code_channel_store), which must NOT be moved into
    # a new thread — that would silently split the channel's one conversation
    # in two. Distinguish by checking the registry.
    from agent.code_channel_store import is_code_channel
    turn_thread_ts: str = thread_ts if (not thread_ts and is_code_channel(channel_id)) else (thread_ts or message_ts)
    try:
        run_agent_turn(
            client=client, say=Say(client=client, channel=channel_id, thread_ts=turn_thread_ts or None),
            say_stream=SayStream(client=client, channel=channel_id, thread_ts=turn_thread_ts or None),
            logger=logger, channel_id=channel_id, thread_ts=turn_thread_ts, message_ts=message_ts,
            user_id=user_id, user_token=os.environ.get("SLACK_USER_TOKEN"),
            text=prompt, history=conversation_store.get_history(channel_id, turn_thread_ts),
            on_behalf_of=owner_id, steered_by=steered_by,
        )
    except Exception:
        logger.exception("Background job wake-up turn failed for %s/%s", channel_id, thread_ts)
