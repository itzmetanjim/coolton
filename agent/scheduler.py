import json
import os
import re
import logging
import uuid
import time
import threading
from concurrent.futures import ThreadPoolExecutor
# datetime used for typing if needed

from slack_sdk import WebClient
from agent.admin_alerts import is_admin
from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

REMINDERS_FILE = "reminders.json"
reminders_lock = threading.Lock()

_scheduler = None


def _load_reminders() -> dict:
    data = load_json(REMINDERS_FILE, default=lambda: {"reminders": []})
    return data if isinstance(data.get("reminders"), list) else {"reminders": []}


def _save_reminders(data: dict):
    save_json(REMINDERS_FILE, data)


REMINDER_RETENTION_SECONDS = 7 * 86400

# Errors no retry fixes: there's no one, or nothing, to DM.
_UNDELIVERABLE_REMINDER_ERRORS = {
    "user_not_found", "channel_not_found", "cannot_dm_bot", "user_disabled", "account_inactive",
}
# Past this, a reminder that still can't be sent is given up on; until then retries back off
# from a minute to an hour between attempts.
_REMINDER_GIVE_UP_AFTER_SECONDS = 24 * 3600
_REMINDER_MAX_RETRY_GAP_SECONDS = 3600


def _prune_sent_reminders(data: dict) -> None:
    """Drop reminders sent more than a week ago so reminders.json doesn't grow
    forever — every reminder ever created otherwise stays in the file (and gets
    re-scanned every 30s by check_reminders) indefinitely.

    Uses .get() rather than direct indexing: this (and _get_due_reminders,
    same reasoning) runs inside the recurring check_reminders job with no
    surrounding try/except at this level — one legacy or hand-edited entry
    missing "sent"/"due_at" would otherwise raise KeyError and silently
    disable reminders on every single run from then on, forever, not just
    skip that one bad entry.
    """
    now = time.time()
    data["reminders"] = [
        r for r in data["reminders"]
        if not (r.get("sent") or r.get("failed")) or now - r.get("due_at", now) < REMINDER_RETENTION_SECONDS
    ]


def schedule_reminder(user_id: str, channel_id: str, text: str, delay_seconds: int) -> str:
    reminder_id = str(uuid.uuid4())[:8]
    due_at = time.time() + delay_seconds
    with reminders_lock:
        data = _load_reminders()
        data["reminders"].append({
            "id": reminder_id,
            "user_id": user_id,
            "channel_id": channel_id,
            "text": text,
            "due_at": due_at,
            "sent": False,
        })
        _prune_sent_reminders(data)
        _save_reminders(data)
    return reminder_id


def _get_due_reminders() -> list[dict]:
    now = time.time()
    with reminders_lock:
        data = _load_reminders()
        due = [
            r for r in data["reminders"]
            if not (r.get("sent") or r.get("failed"))
            and max(r.get("due_at", float("inf")), r.get("retry_at", 0)) <= now
        ]
        return due


def _mark_sent(reminder_id: str):
    with reminders_lock:
        data = _load_reminders()
        for r in data["reminders"]:
            if r["id"] == reminder_id:
                r["sent"] = True
                break
        _prune_sent_reminders(data)
        _save_reminders(data)


def _record_reminder_failure(reminder_id: str, error: str) -> None:
    """Retry later, backing off, or give up: on an error no retry fixes, or once the
    reminder is a day overdue. Retrying every 30 seconds forever is what this replaces."""
    now = time.time()
    with reminders_lock:
        data = _load_reminders()
        for r in data["reminders"]:
            if r["id"] != reminder_id:
                continue
            r["attempts"] = r.get("attempts", 0) + 1
            r["last_error"] = error
            if error in _UNDELIVERABLE_REMINDER_ERRORS or now - r.get("due_at", now) > _REMINDER_GIVE_UP_AFTER_SECONDS:
                r["failed"] = True
                logger.error("Gave up on reminder %s after %d attempt(s): %s", reminder_id, r["attempts"], error)
            else:
                r["retry_at"] = now + min(30 * 2 ** r["attempts"], _REMINDER_MAX_RETRY_GAP_SECONDS)
            break
        _save_reminders(data)


# ---------------------------------------------------------------------------
# Recurring scheduled tasks (cron). Built on the same BackgroundScheduler.
# ---------------------------------------------------------------------------

SCHEDULED_TASKS_FILE = "scheduled_tasks.json"
scheduled_tasks_lock = threading.Lock()
MIN_SCHEDULE_INTERVAL_SECONDS = 30 * 60
# Firing had no effect at all until now (see _fire_task) — nothing bounded how
# many a single user could pile up. Now that firing actually runs a real
# agent turn, an unbounded pile of tasks is an unbounded pile of autonomous
# turns; cap it per user.
MAX_TASKS_PER_USER = 20


def _load_tasks() -> dict:
    data = load_json(SCHEDULED_TASKS_FILE, default=lambda: {"tasks": []})
    return data if isinstance(data.get("tasks"), list) else {"tasks": []}


def _save_tasks(data: dict):
    save_json(SCHEDULED_TASKS_FILE, data)


def _resolve_tz(timezone: str):
    import zoneinfo
    return zoneinfo.ZoneInfo(timezone)


# croniter's random field ('R', 'R(0-29)', 'R/10'), not the r in a name like 'fri' or 'mar'.
_RANDOM_FIELD = re.compile(r"(?<![a-z])r(?![a-z])", re.IGNORECASE)


def _validate_cron(cron: str, timezone: str) -> tuple[bool, str, float | None]:
    """Validate a cron expression and return the next fire time (epoch float)."""
    try:
        tz = _resolve_tz(timezone)
    except Exception:
        return False, f"Invalid timezone '{timezone}'. Use an IANA name like UTC or Asia/Dhaka.", None

    from datetime import datetime
    from croniter import croniter

    if _RANDOM_FIELD.search(cron):
        # croniter picks a new value for R every time it reads the text, so the run time
        # shown and the one that fires (and the gap checked below) would all differ.
        return False, f"Refusing '{cron}': random (R) fields aren't supported. Pick a fixed time.", None
    try:
        iterator = croniter(cron, datetime.now(tz))
        t1 = iterator.get_next(float)
        t2 = iterator.get_next(float)
        shortest = _shortest_gap_seconds(cron)
    except (ValueError, KeyError, Exception) as e:
        return False, f"Invalid cron expression '{cron}': {e}", None

    # The next two fire times alone miss a burst that's just ended ('* 9 * * *' made at
    # 09:58 is 23 hours from its second run, then fires 60 times the next morning).
    if min(t2 - t1, shortest) < MIN_SCHEDULE_INTERVAL_SECONDS:
        mins = int(MIN_SCHEDULE_INTERVAL_SECONDS / 60)
        return False, (
            f"Refusing '{cron}': it fires more often than every {mins} minutes. "
            f"Use a wider step (e.g. '*/{mins} * * * *') or a less frequent schedule."
        ), None
    return True, "", t1


def _shortest_gap_seconds(cron: str) -> float:
    """The shortest time between two runs of `cron`, whatever day it is. A day's runs
    are every hour x minute pair, so that's the smallest gap between those, or from the
    day's last run to the first one the next day (counted even when the next day doesn't
    run, so it's never too long)."""
    from croniter import croniter

    fields, _ = croniter.expand(cron)
    if len(fields) > 5 and (fields[5] == ["*"] or len(fields[5]) > 1):
        return 1.0  # several runs a minute (croniter's sixth field is seconds)
    minutes = range(60) if fields[0] == ["*"] else fields[0]
    hours = range(24) if fields[1] == ["*"] else fields[1]
    times = sorted({h * 60 + m for h in hours for m in minutes})
    gaps = [b - a for a, b in zip(times, times[1:])] + [1440 - times[-1] + times[0]]
    return min(gaps) * 60.0


def _cron_trigger(cron: str, tz):
    """An APScheduler trigger that fires when croniter says `cron` runs. croniter is what
    validates a task and shows its next run; APScheduler's own CronTrigger.from_crontab reads
    the same text differently (weekday 0 is Monday, not Sunday) and refuses some of what
    croniter takes (@daily, weekday 7), so its runs drifted from the ones shown or crashed
    startup."""
    from datetime import datetime

    from apscheduler.triggers.base import BaseTrigger
    from croniter import croniter

    class CroniterTrigger(BaseTrigger):
        def __init__(self):
            # One croniter for the job's life (a bad expression fails here, not when the
            # scheduler asks for a time): a fresh one per run would pick a stored task's
            # random 'R' field anew every time, so its runs could bunch up.
            self._iter = croniter(cron, datetime.now(tz))
            self._lock = threading.Lock()

        def get_next_fire_time(self, previous_fire_time, now):
            start = (previous_fire_time or now).astimezone(tz)
            with self._lock:
                self._iter.set_current(start, force=True)
                return self._iter.get_next(datetime)

        def __str__(self):
            return f"cron[{cron}]"

    return CroniterTrigger()


def _add_cron_job(task: dict):
    if _scheduler is None:
        return
    import zoneinfo
    try:
        tz = _resolve_tz(task.get("timezone", "UTC"))
    except Exception:
        tz = zoneinfo.ZoneInfo("UTC")
    job_id = f"scheduled_task:{task['id']}"
    try:
        _scheduler.remove_job(job_id)
    except Exception:
        pass
    if task.get("paused"):
        return
    trigger = _cron_trigger(task["cron"], tz)
    _scheduler.add_job(
        _fire_task, trigger, args=[task["id"]], id=job_id, replace_existing=True
    )


def _sync_cron_jobs():
    """Reconcile APScheduler jobs with the stored tasks (safe to call anytime)."""
    if _scheduler is None:
        return
    with scheduled_tasks_lock:
        data = _load_tasks()
        stored_ids = {t["id"] for t in data["tasks"]}
    for job in _scheduler.get_jobs():
        if job.id.startswith("scheduled_task:"):
            task_id = job.id.split(":", 1)[1]
            if task_id not in stored_ids:
                try:
                    _scheduler.remove_job(job.id)
                except Exception:
                    pass
    with scheduled_tasks_lock:
        for task in _load_tasks()["tasks"]:
            try:
                _add_cron_job(task)
            except Exception:
                # One bad stored task mustn't stop the others (or startup).
                logger.exception("Scheduled task %s: couldn't schedule cron %r", task.get("id"), task.get("cron"))


# Runs each fired task's real agent turn off of APScheduler's own worker
# thread, so a slow/long turn can never block other cron jobs (including other
# users' scheduled tasks) from firing on time.
_task_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="scheduled-task")


def _task_prompt(task: dict) -> str:
    """What a fired task's turn is asked: its prompt, with a note saying how to stay
    quiet and how to end itself when the task is quiet or has a stop condition."""
    notes = []
    if task.get("quiet"):
        notes.append(
            "This task is quiet: check what it asks, and if nothing changed since your last report in "
            "this thread, call skip() without posting, reacting or sending anything first; reply only "
            "when there's something to report."
        )
    if task.get("until"):
        notes.append(
            "It has a stop condition, the creator's own words on the \"Stop condition:\" line after this "
            "note. If it now holds, call complete_scheduled_task_tool (through call_tool, with a one-line "
            "reason) and then give your final note."
        )
    if not notes:
        return task["prompt"]
    # The stop condition is its creator's text, like the prompt: it goes after the note,
    # never inside it, so it can't pass for part of a system note.
    until = f"Stop condition: {task['until']}\n\n" if task.get("until") else ""
    return f"[SYSTEM: scheduled task {task['id']} fired. " + " ".join(notes) + "]\n" + until + task["prompt"]


def _remove_task(task_id: str) -> dict | None:
    """Delete a stored task and its cron job. Returns the task, or None if it was gone."""
    with scheduled_tasks_lock:
        data = _load_tasks()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if task is None:
            return None
        data["tasks"] = [t for t in data["tasks"] if t["id"] != task_id]
        _save_tasks(data)
    if _scheduler:
        try:
            _scheduler.remove_job(f"scheduled_task:{task_id}")
        except Exception:
            pass
    return task


def _update_task(task_id: str, **fields) -> None:
    with scheduled_tasks_lock:
        data = _load_tasks()
        updated = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if updated:
            updated.update(fields)
            _save_tasks(data)


def _advance_task(task_id: str, thread_ts: str | None = None, message_ts: str = "") -> None:
    """Record a run now and work out the next one. `thread_ts` (None: no new run was
    started) is where this run is, saved now, not when the turn ends: Run now checks
    that thread for a run still going, and App Home links the run in progress."""
    with scheduled_tasks_lock:
        data = _load_tasks()
        updated = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if updated:
            updated["last_run_at"] = time.time()
            if thread_ts is not None:
                updated["last_thread_ts"], updated["last_message_ts"] = thread_ts, message_ts
            tz = updated.get("timezone", "UTC")
            try:
                from datetime import datetime
                from croniter import croniter
                updated["next_run_at"] = croniter(updated["cron"], datetime.now(_resolve_tz(tz))).get_next(float)
            except Exception:
                updated["next_run_at"] = None
            _save_tasks(data)


def _fire_task(task_id: str, force: bool = False):
    """When cron fires: post a banner announcing the task, then run its prompt
    as a real agent turn threaded off that banner (or the task's own origin
    thread, if it had one).

    A quiet task posts no banner (only once, to start a thread, when it was made
    at channel level) and its turn shows no plan block, so a run with nothing to
    report posts nothing at all. A task past its expires_at is deleted instead.

    Previously this only posted the banner via chat.postMessage and stopped —
    both listeners.events.message and .app_mentioned drop every message with
    a bot_id, so nothing ever consumed it and the prompt silently never ran,
    despite create_scheduled_task_tool advertising a working recurring-task
    feature end to end.

    `force` (Run now, run_scheduled_task_now) runs a paused task too, leaving it paused.
    """
    with scheduled_tasks_lock:
        data = _load_tasks()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if not task or (task.get("paused") and not force):
            return

    from agent.ban_store import is_banned
    from agent.rfc_tags import member_error

    expired = bool(task.get("expires_at")) and time.time() >= task["expires_at"]
    if expired:
        # A stop condition that never came true mustn't keep a task running for months.
        _remove_task(task_id)
        logger.info("Scheduled task %s expired and was deleted", task_id)

    if is_banned(task["user_id"]):
        logger.warning("Scheduled task %s: owner %s is banned; not firing", task_id, task["user_id"])
        return
    from web.runner import WEB_CHANNEL_ID
    if task["channel_id"] == WEB_CHANNEL_ID:
        # Made in the web UI: it runs in its web conversation, not through Slack.
        _fire_web_task(task, expired)
        return
    if member_error(task["channel_id"]):
        logger.warning("Scheduled task %s: %s is tagged no-agents-as-members; not firing", task_id, task["channel_id"])
        return

    bot_token = os.environ.get("SLACK_BOT_TOKEN")
    if not bot_token:
        logger.error("Scheduled task %s: no bot token", task_id)
        return

    client = WebClient(token=bot_token)
    from agent.attribution import attribute_text
    from agent.code_channel_store import is_code_channel
    from agent.mentions import defuse_mass_mentions

    if expired:
        why = f' before "{defuse_mass_mentions(task["until"])}" came true' if task.get("until") else ""
        note = attribute_text(
            f":hourglass: Scheduled task `{task_id}` reached its expiry date{why}, so it's been deleted.",
            task["user_id"],
        )
        try:
            client.chat_postMessage(channel=task["channel_id"], text=note, thread_ts=task["thread_ts"] or None)
        except Exception as e:
            logger.error("Scheduled task %s expiry note failed: %s", task_id, e)
        return

    quiet = bool(task.get("quiet"))
    # thread_ts "" is either "no thread: start one" or a code channel's one
    # channel-level conversation, which must stay at channel level (the same rule
    # agent.background_jobs_poller._wake_slack follows).
    channel_level = not task["thread_ts"] and is_code_channel(task["channel_id"])
    known_thread = bool(task["thread_ts"]) or channel_level

    if known_thread:
        from agent.active_runs import is_run_active
        if is_run_active(task["channel_id"], task["thread_ts"]):
            # The last run (or someone's turn) is still going in this thread: don't race it.
            logger.info("Scheduled task %s: a run is still active in its thread; skipping this run", task_id)
            _advance_task(task_id)
            # Neither a success nor a failure: it doesn't touch the failure streak.
            _update_task(task_id, last_outcome="busy")
            return

    if quiet and known_thread:
        thread_ts = message_ts = task["thread_ts"]
    else:
        # The prompt is whatever its creator wrote: credit them, and never let it ping a
        # group (it's posted again every time a loud task fires).
        banner = attribute_text(f":timer_clock: *Scheduled task:* {defuse_mass_mentions(task['prompt'])}", task["user_id"])
        try:
            response = client.chat_postMessage(
                channel=task["channel_id"],
                text=banner,
                thread_ts=task["thread_ts"] or None,
            )
        except Exception as e:
            logger.error("Scheduled task %s post failed: %s", task_id, e)
            _record_task_outcome(client, task_id, f"error:coolton couldn't post the task's banner ({_slack_error(e)})")
            return
        message_ts = response["ts"]
        thread_ts = task["thread_ts"] if known_thread else message_ts
        if quiet:
            # A quiet task made at channel level gets one thread, started here, and
            # every later run stays in it instead of posting a new banner.
            _update_task(task_id, thread_ts=thread_ts)

    _advance_task(task_id, thread_ts, message_ts)

    logger.info("Scheduled task %s fired to %s", task_id, task["channel_id"])
    _task_executor.submit(
        _run_scheduled_turn, client, task["channel_id"], thread_ts, message_ts,
        task["user_id"], _task_prompt(task), quiet, task_id,
    )


def _fire_web_task(task: dict, expired: bool) -> None:
    """_fire_task for a task made in the web UI: its thread_ts is the web
    conversation it was made in, and each run is a turn there (web.runner), with
    the same quiet, busy, expiry and failure-streak rules as a Slack task."""
    from agent.active_runs import is_run_active
    from agent.attribution import attribute_text
    from agent.mentions import defuse_mass_mentions
    from web import conversation_log as log
    from web.runner import WEB_CHANNEL_ID

    task_id, conversation_id = task["id"], task["thread_ts"]
    meta = log.get_conversation_meta(conversation_id) if conversation_id else None
    if not meta or meta.get("owner_id") != task["user_id"]:
        # Deleted (or never the owner's): writing to it would bring its log back.
        if not expired:
            logger.warning("Scheduled task %s: web conversation %s is gone; pausing", task_id, conversation_id)
            with scheduled_tasks_lock:
                data = _load_tasks()
                stored = next((t for t in data["tasks"] if t["id"] == task_id), None)
                if stored:
                    stored.update(paused=True, last_outcome="error",
                                  last_error="the web conversation it was made in was deleted")
                    _save_tasks(data)
                    _add_cron_job(stored)  # paused: this only removes the job
        return
    if expired:
        why = f' before "{defuse_mass_mentions(task["until"])}" came true' if task.get("until") else ""
        log.append_event(conversation_id, {"type": "agent_message", "variant": "final", "text":
                         f":hourglass: Scheduled task `{task_id}` reached its expiry date{why}, so it's been deleted."})
        return
    if is_run_active(WEB_CHANNEL_ID, conversation_id):
        logger.info("Scheduled task %s: a run is still active in its conversation; skipping this run", task_id)
        _advance_task(task_id)
        _update_task(task_id, last_outcome="busy")
        return
    quiet = bool(task.get("quiet"))
    banner = None if quiet else attribute_text(
        f":timer_clock: *Scheduled task:* {defuse_mass_mentions(task['prompt'])}", task["user_id"])
    _advance_task(task_id, conversation_id, "")
    logger.info("Scheduled task %s fired to web conversation %s", task_id, conversation_id)
    _task_executor.submit(_run_scheduled_web_turn, conversation_id, task["user_id"], _task_prompt(task),
                          banner, quiet, task_id)


def _run_scheduled_web_turn(conversation_id: str, user_id: str, prompt: str, banner: str | None,
                            quiet: bool, task_id: str) -> None:
    from web.runner import run_scheduled_turn

    try:
        outcome = run_scheduled_turn(conversation_id, user_id, prompt, banner, quiet, task_id)
    except Exception as e:
        logger.exception("Scheduled task turn failed for web conversation %s", conversation_id)
        outcome = f"error:{type(e).__name__}"
    # The bot client is only for the owner's DM if this run pauses the task.
    _record_task_outcome(WebClient(token=os.environ.get("SLACK_BOT_TOKEN", "")), task_id, outcome,
                         thread_ts=conversation_id)


def _run_scheduled_turn(client: WebClient, channel_id: str, thread_ts: str, message_ts: str, user_id: str,
                        prompt: str, quiet: bool = False, task_id: str = "") -> None:
    """Run a scheduled task's prompt through the exact same turn pipeline a
    real Slack message runs through (listeners.events.turn.run_agent_turn) —
    Say/SayStream are the same helpers Bolt hands a real event listener,
    built directly here since there's no incoming event to hand them to us."""
    from slack_bolt import Say, SayStream

    from listeners.events.turn import run_agent_turn
    from thread_context import conversation_store

    say = Say(client=client, channel=channel_id, thread_ts=thread_ts or None)
    say_stream = SayStream(client=client, channel=channel_id, thread_ts=thread_ts or None)
    try:
        outcome = run_agent_turn(
            client=client, say=say, say_stream=say_stream, logger=logger,
            channel_id=channel_id, thread_ts=thread_ts, message_ts=message_ts,
            user_id=user_id, user_token=os.environ.get("SLACK_USER_TOKEN"),
            text=prompt, history=conversation_store.get_history(channel_id, thread_ts),
            quiet=quiet, scheduled_task_id=task_id,
        )
    except Exception as e:
        logger.exception("Scheduled task turn failed for %s/%s", channel_id, thread_ts)
        outcome = f"error:{type(e).__name__}"
    if task_id:
        if outcome == "skipped":
            logger.info("Scheduled task %s: nothing to report", task_id)
        _record_task_outcome(client, task_id, outcome, thread_ts=thread_ts, message_ts=message_ts)


def complete_scheduled_task(task_id: str, reason: str, channel_id: str, thread_ts: str) -> str:
    """End a task whose stop condition came true, from that task's own run: only a
    run in the task's channel (and its thread, when it has one) may end it."""
    with scheduled_tasks_lock:
        task = next((t for t in _load_tasks()["tasks"] if t["id"] == task_id), None)
    if task is None:
        return f"Error: scheduled task {task_id} no longer exists."
    if task["channel_id"] != channel_id or (task["thread_ts"] and task["thread_ts"] != thread_ts):
        return "Error: this run can only end the scheduled task it belongs to."
    if _remove_task(task_id) is None:
        return f"Error: scheduled task {task_id} no longer exists."
    logger.info("Scheduled task %s completed at %s: %s", task_id, time.time(), reason[:300])
    return f"Scheduled task {task_id} is done and has been deleted. Now give your final note."


# ---------------------------------------------------------------------------
# Run controls: each run's outcome, a failure streak that pauses a broken task,
# and Run now.
# ---------------------------------------------------------------------------

# This many failed runs in a row pause a task and DM its owner, so a broken task
# doesn't spend its owner's budget every half hour for months.
MAX_CONSECUTIVE_FAILURES = 3
# Run now waits this long after a task's last run (or Run now click).
RUN_NOW_COOLDOWN_SECONDS = 5 * 60
_MAX_ERROR_CHARS = 300


def _slack_error(e: Exception) -> str:
    response = getattr(e, "response", None)
    try:
        return response["error"]
    except Exception:
        return type(e).__name__


def _record_task_outcome(client, task_id: str, outcome: str | None, thread_ts: str = "", message_ts: str = "") -> None:
    """Save how a run ended on its task, and pause the task once it has failed
    MAX_CONSECUTIVE_FAILURES times in a row. Running out of daily budget is the owner's
    budget, not the task, so it neither counts nor resets the streak; nor does an
    outage (no AI model answered: it would pause everyone's tasks at once) or a
    refused turn."""
    outcome = outcome or "ok"
    paused_now = None
    with scheduled_tasks_lock:
        data = _load_tasks()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if task is None:
            return
        task["last_outcome"] = outcome.split(":", 1)[0]
        if thread_ts:
            task["last_thread_ts"], task["last_message_ts"] = thread_ts, message_ts or thread_ts
        if outcome.startswith("error:"):
            # turn_errors' lines start with an emoji (":warning: ..."); App Home adds its own.
            error = re.sub(r"^:[a-z0-9_+-]+:\s*", "", outcome.removeprefix("error:").strip())
            task["last_error"] = error[:_MAX_ERROR_CHARS]
            task["consecutive_failures"] = task.get("consecutive_failures", 0) + 1
            if task["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES and not task.get("paused"):
                task["paused"] = True
                paused_now = dict(task)
        elif outcome in ("ok", "skipped"):
            task["consecutive_failures"] = 0
            task.pop("last_error", None)
        _save_tasks(data)
        if paused_now:
            # Under the lock, so a resume landing right after can't have its new job removed.
            _add_cron_job(paused_now)  # paused: this only removes the job
    if paused_now:
        _dm_auto_paused(client, paused_now)


def _dm_auto_paused(client, task: dict) -> None:
    from agent.mentions import defuse_mass_mentions

    prompt = " ".join(task["prompt"].split())  # one line, so all of it sits in the quote
    prompt = prompt[:150] + ("..." if len(prompt) > 150 else "")
    text = defuse_mass_mentions(
        f":double_vertical_bar: I paused your scheduled task in {_where(task['channel_id'])} after "
        f"{task['consecutive_failures']} failed runs in a row:\n> {prompt}\n"
        f"Last error: {task.get('last_error') or 'unknown'}\n"
        "Resume it (or try *Run now*) from my App Home once it's fixed."
    )
    try:
        client.chat_postMessage(channel=task["user_id"], text=text)
    except Exception:
        logger.exception("Couldn't DM %s that scheduled task %s was paused", task["user_id"], task["id"])


def _where(channel_id: str) -> str:
    """Where a task runs, for Slack text: its channel, or the web UI."""
    return "the web UI" if channel_id == "web" else f"<#{channel_id}>"  # web.runner.WEB_CHANNEL_ID


def run_scheduled_task_now(user_id: str, task_id: str) -> str:
    """Run a task once, right away, as its owner (spending their budget like any run).
    A paused task stays paused. Refused while the task is running or within
    RUN_NOW_COOLDOWN_SECONDS of its last run."""
    task, err = _get_owned_task(user_id, task_id)
    if err:
        return err
    # _fire_task skips these quietly; say so here instead of "Running ..." and then nothing.
    from agent.ban_store import is_banned
    from agent.rfc_tags import member_error

    if is_banned(task["user_id"]):
        return "Error: that task's owner is banned from coolton, so it doesn't run."
    channel_error = member_error(task["channel_id"])
    if channel_error:
        return f"Error: that task can't run: {channel_error}."
    from agent.active_runs import is_run_active

    # "" is a code channel's channel-level conversation (see _fire_task); elsewhere it
    # just means the task has no thread of its own.
    threads = {task.get("thread_ts"), task.get("last_thread_ts")} - {None}
    if "" in threads:
        from agent.code_channel_store import is_code_channel
        if not is_code_channel(task["channel_id"]):
            threads.discard("")
    if any(is_run_active(task["channel_id"], ts) for ts in threads):
        return "Error: that task is running right now."
    with scheduled_tasks_lock:
        data = _load_tasks()
        stored = next((t for t in data["tasks"] if t["id"] == task_id), None)
        if stored is None:
            return f"Error: No scheduled task with id '{task_id}'."
        last = max(stored.get("last_run_at") or 0, stored.get("run_now_at") or 0)
        wait = RUN_NOW_COOLDOWN_SECONDS - (time.time() - last)
        if wait > 0:
            return f"Error: that task ran less than {RUN_NOW_COOLDOWN_SECONDS // 60} minutes ago; try again in {int(wait // 60) + 1} min."
        stored["run_now_at"] = time.time()
        _save_tasks(data)
    _task_executor.submit(_fire_task, task_id, force=True)
    return f"Running scheduled task {task_id} now."


MAX_UNTIL_CHARS = 300
DEFAULT_UNTIL_EXPIRY_DAYS = 30
MAX_EXPIRY_DAYS = 90


def create_scheduled_task(
    user_id: str, channel_id: str, thread_ts: str, prompt: str,
    cron: str, timezone: str = "UTC", quiet: bool = False, until: str = "", expires_days: int = 0,
) -> str:
    """Create a recurring cron task that posts `prompt` to the origin thread/channel.

    `quiet`: post nothing on a run with nothing to report. `until`: a stop condition the
    run checks; once it holds the task ends itself. `expires_days`: delete the task after
    this many days (0 means never, or DEFAULT_UNTIL_EXPIRY_DAYS for an `until` task, which
    always expires)."""
    if not prompt or not prompt.strip():
        return "Error: prompt is required."
    if not cron or not cron.strip():
        return "Error: cron expression is required."
    if len(prompt) > 2000:
        return "Error: prompt too long (max 2000 chars)."
    # One line: it's quoted back into every run's prompt and shown in task lists.
    until = " ".join((until or "").split())
    if len(until) > MAX_UNTIL_CHARS:
        return f"Error: stop condition too long (max {MAX_UNTIL_CHARS} chars)."
    if expires_days < 0 or expires_days > MAX_EXPIRY_DAYS:
        return f"Error: expires_days must be between 0 and {MAX_EXPIRY_DAYS}."
    if until and not expires_days:
        expires_days = DEFAULT_UNTIL_EXPIRY_DAYS
    ok, err, next_run = _validate_cron(cron.strip(), timezone)
    if not ok:
        return f"Error: {err}"
    from agent.mentions import defuse_mass_mentions

    task_id = str(uuid.uuid4())[:8]
    now = time.time()
    task = {
        "id": task_id,
        "user_id": user_id,
        "channel_id": channel_id,
        "thread_ts": thread_ts or "",
        "prompt": prompt.strip(),
        "cron": cron.strip(),
        "timezone": timezone,
        "paused": False,
        "created_at": now,
        "last_run_at": None,
        "next_run_at": next_run,
        "quiet": bool(quiet),
        "until": defuse_mass_mentions(until),
        "expires_at": now + expires_days * 86400 if expires_days else None,
    }
    with scheduled_tasks_lock:
        data = _load_tasks()
        owned = sum(1 for t in data["tasks"] if t["user_id"] == user_id)
        if owned >= MAX_TASKS_PER_USER:
            return f"Error: you already have {MAX_TASKS_PER_USER} scheduled tasks (the max). Delete or pause one first."
        data["tasks"].append(task)
        _save_tasks(data)
    _add_cron_job(task)
    extras = []
    if quiet:
        extras.append("quiet: posts only when there's something to report")
    if until:
        extras.append(f"ends itself once: {task['until']}")
    if task["expires_at"]:
        extras.append(f"expires {_format_ts(task['expires_at'])}")
    extra = f" [{'; '.join(extras)}]" if extras else ""
    return (f"Created scheduled task {task_id} (cron '{task['cron']}' tz {timezone}){extra}. "
            f"Next run: {_format_ts(next_run)}")


def _format_ts(ts: float | None) -> str:
    if not ts:
        return "n/a"
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def list_scheduled_tasks(user_id: str, view_all: bool = False, admin=None) -> str:
    """List scheduled tasks. Non-admins only see their own. `admin`: whether an admin's
    rights may be used, asked when needed (agent.turn_guard.admin_rights); default is_admin."""
    with scheduled_tasks_lock:
        data = _load_tasks()
        if view_all and (admin or (lambda: is_admin(user_id)))():
            tasks = data["tasks"]
        else:
            tasks = [t for t in data["tasks"] if t["user_id"] == user_id]
    if not tasks:
        return "No scheduled tasks found."
    lines = []
    for t in sorted(tasks, key=lambda x: x.get("created_at", 0)):
        status = "paused" if t.get("paused") else "active"
        if t.get("quiet"):
            status += ", quiet"
        until = f"\n  until: {t['until']}" if t.get("until") else ""
        thread = f" thread {t['thread_ts']}" if t.get("thread_ts") else ""
        lines.append(
            f"- `{t['id']}` [{status}] cron '{t['cron']}' tz {t.get('timezone', 'UTC')} "
            f"→ {t['channel_id']}{thread}\n"
            f"  prompt: {t['prompt'][:120]}\n"
            f"  next: {_format_ts(t.get('next_run_at'))} | last: {_format_ts(t.get('last_run_at'))}"
            + (f" ({_outcome_label(t)})" if t.get("last_outcome") else "") + until
        )
    return "\n".join(lines)


def _outcome_label(t: dict) -> str:
    """How a task's last run ended, in words (last_outcome is the kind run_agent_turn
    returned, or "busy" for a run skipped because the thread was still busy)."""
    outcome = t.get("last_outcome", "")
    if outcome == "error":
        return f"failed: {t.get('last_error') or 'unknown error'}"
    return {"skipped": "nothing to report", "busy": "skipped: a run was still going",
            "over_budget": "skipped: out of daily budget", "unavailable": "no AI model answered",
            "refused": "refused"}.get(outcome, outcome)


def user_tasks(user_id: str) -> list[dict]:
    """`user_id`'s scheduled tasks, for App Home and web settings."""
    with scheduled_tasks_lock:
        tasks = [t for t in _load_tasks()["tasks"] if t.get("user_id") == user_id]
    return [{"id": t["id"], "prompt": t["prompt"], "cron": t["cron"], "timezone": t.get("timezone", "UTC"),
             "paused": bool(t.get("paused")), "next_run_at": t.get("next_run_at"),
             "channel_id": t.get("channel_id", ""), "quiet": bool(t.get("quiet")),
             "until": t.get("until", ""), "expires_at": t.get("expires_at"), **_run_fields(t)}
            for t in sorted(tasks, key=lambda x: x.get("created_at", 0))]


def _run_fields(t: dict) -> dict:
    """The last run's outcome and where it is, for App Home and web settings."""
    return {"last_run_at": t.get("last_run_at"), "last_outcome": t.get("last_outcome", ""),
            "last_error": t.get("last_error", ""), "consecutive_failures": t.get("consecutive_failures", 0),
            "last_run_link": _run_link(t.get("channel_id", ""), t.get("last_thread_ts", ""), t.get("last_message_ts", ""))}


def _run_link(channel_id: str, thread_ts: str, message_ts: str) -> str:
    """A link to a run's first message: in its thread, or at channel level (a code
    channel's channel-level conversation has no thread_ts)."""
    message_ts = message_ts or thread_ts
    if not channel_id or not message_ts or channel_id == "web":  # web.runner.WEB_CHANNEL_ID: not in Slack
        return ""
    link = f"https://slack.com/archives/{channel_id}/p{message_ts.replace('.', '')}"
    return link if not thread_ts or message_ts == thread_ts else f"{link}?thread_ts={thread_ts}&cid={channel_id}"


def tasks_in(channel_id: str, thread_ts: str | None) -> list[dict]:
    """Scheduled tasks that post to this thread (thread_ts None: anywhere in the channel), for !status."""
    with scheduled_tasks_lock:
        return [dict(t) for t in _load_tasks()["tasks"] if t.get("channel_id") == channel_id
                and (thread_ts is None or t.get("thread_ts", "") == thread_ts)]


def user_reminders(user_id: str) -> list[dict]:
    """`user_id`'s pending reminders, soonest first."""
    with reminders_lock:
        reminders = _load_reminders().get("reminders", [])
    pending = [{"id": r["id"], "text": r["text"], "due_at": r["due_at"]} for r in reminders
               if r.get("user_id") == user_id and not r.get("sent") and not r.get("failed")]
    return sorted(pending, key=lambda r: r["due_at"])


def cancel_reminder(user_id: str, reminder_id: str) -> str:
    """Delete one of `user_id`'s pending reminders."""
    with reminders_lock:
        data = _load_reminders()
        mine = [r for r in data["reminders"] if r.get("id") == reminder_id and r.get("user_id") == user_id
                and not r.get("sent")]
        if not mine:
            return f"Error: you have no pending reminder #{reminder_id}."
        data["reminders"] = [r for r in data["reminders"] if r not in mine]
        _save_reminders(data)
    return f"Cancelled reminder #{reminder_id}."


def _get_owned_task(user_id: str, task_id: str, admin=None) -> tuple[dict | None, str]:
    """Fetch a task by id, enforcing that the caller owns it (or is admin)."""
    with scheduled_tasks_lock:
        data = _load_tasks()
        task = next((t for t in data["tasks"] if t["id"] == task_id), None)
    if not task:
        return None, f"Error: No scheduled task with id '{task_id}'."
    if task["user_id"] != user_id and not (admin or (lambda: is_admin(user_id)))():
        return None, "Error: You can only manage tasks you created."
    return task, ""


def pause_scheduled_task(user_id: str, task_id: str, admin=None) -> str:
    task, err = _get_owned_task(user_id, task_id, admin)
    if err:
        return err
    with scheduled_tasks_lock:
        data = _load_tasks()
        for t in data["tasks"]:
            if t["id"] == task_id:
                t["paused"] = True
                break
        _save_tasks(data)
    if _scheduler:
        try:
            _scheduler.remove_job(f"scheduled_task:{task_id}")
        except Exception:
            pass
    return f"Paused scheduled task {task_id}."


def resume_scheduled_task(user_id: str, task_id: str, admin=None) -> str:
    task, err = _get_owned_task(user_id, task_id, admin)
    if err:
        return err
    if task.get("expires_at") and time.time() >= task["expires_at"]:
        # A paused task never fires, so its expiry is only noticed here.
        _remove_task(task_id)
        return f"Scheduled task {task_id} passed its expiry date while paused, so it's been deleted instead."
    with scheduled_tasks_lock:
        data = _load_tasks()
        updated_task = None
        for t in data["tasks"]:
            if t["id"] == task_id:
                t["paused"] = False
                t["consecutive_failures"] = 0  # a fresh start after an auto-pause
                updated_task = t
                break
        _save_tasks(data)
    # Use the just-updated (paused=False) task, not the stale copy from
    # _get_owned_task's earlier _load_tasks() snapshot — passing the stale one
    # (still paused=True) makes _add_cron_job silently no-op, so the task
    # reports "resumed" but never actually gets re-registered with APScheduler
    # until the next full restart-time _sync_cron_jobs().
    if updated_task:
        _add_cron_job(updated_task)
    return f"Resumed scheduled task {task_id}."


def delete_scheduled_task(user_id: str, task_id: str, admin=None) -> str:
    task, err = _get_owned_task(user_id, task_id, admin)
    if err:
        return err
    _remove_task(task_id)
    return f"Deleted scheduled task {task_id}."


# ---------------------------------------------------------------------------
# One-off waits: "pause this conversation for N seconds, then let the agent
# keep reasoning in it" — distinct from create_scheduled_task (recurring,
# 30-minute floor) and schedule_reminder (a static DM with no further
# reasoning). Modeled on gorkie's `wait` tool. Built on the same
# BackgroundScheduler, but a "date" trigger (fires once) instead of cron.
# ---------------------------------------------------------------------------

WAIT_TASKS_FILE = "wait_tasks.json"
wait_tasks_lock = threading.Lock()
# Longer than this and it's not really a "wait" anymore — point the model at
# schedule_reminder_tool (one-time, no further reasoning) or
# create_scheduled_task_tool (recurring) instead.
MAX_WAIT_SECONDS = 6 * 3600
WAIT_RETENTION_SECONDS = 7 * 86400


def _load_waits() -> dict:
    try:
        with open(WAIT_TASKS_FILE, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict) or "waits" not in data:
            return {"waits": []}
        return data
    except (FileNotFoundError, json.JSONDecodeError):
        return {"waits": []}


def _save_waits(data: dict):
    temp = f"{WAIT_TASKS_FILE}.tmp"
    with open(temp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(temp, WAIT_TASKS_FILE)


def _prune_fired_waits(data: dict) -> None:
    now = time.time()
    data["waits"] = [
        w for w in data["waits"]
        if not w.get("fired") or now - w.get("fire_at", now) < WAIT_RETENTION_SECONDS
    ]


def _add_wait_job(wait: dict) -> None:
    if _scheduler is None:
        return
    job_id = f"wait:{wait['id']}"
    try:
        _scheduler.remove_job(job_id)
    except Exception:
        pass
    if wait.get("fired"):
        return
    from datetime import datetime, timezone
    run_date = datetime.fromtimestamp(wait["fire_at"], timezone.utc)
    # misfire_grace_time=None: always fire regardless of how overdue — a wait
    # that was already due when the process restarted must still resume the
    # conversation, not silently vanish because it missed some default grace
    # window.
    _scheduler.add_job(
        _fire_wait, "date", run_date=run_date, args=[wait["id"]],
        id=job_id, replace_existing=True, misfire_grace_time=None,
    )


def _sync_wait_jobs():
    """Reconcile APScheduler jobs with stored waits (safe to call anytime) —
    same pattern as _sync_cron_jobs, so a wait started before a restart still
    fires instead of being lost."""
    if _scheduler is None:
        return
    with wait_tasks_lock:
        data = _load_waits()
    for wait in data["waits"]:
        if not wait.get("fired"):
            _add_wait_job(wait)


def _fire_wait(wait_id: str, early_because: str = "") -> None:
    with wait_tasks_lock:
        data = _load_waits()
        wait = next((w for w in data["waits"] if w["id"] == wait_id), None)
        if not wait or wait.get("fired"):
            return
        wait["fired"] = True
        _prune_fired_waits(data)
        _save_waits(data)

    from agent.ban_store import is_banned
    if is_banned(wait["user_id"]):
        logger.info("Wait %s: owner %s is banned; not firing", wait_id, wait["user_id"])
        return

    channel_id, thread_ts = wait["channel_id"], wait["thread_ts"]
    over = f"your wait ended early: {early_because}" if early_because else f"your {int(wait.get('seconds', 0))}s wait is over"
    prompt = (
        f"[SYSTEM: {over} (you were waiting for: {wait['reason']}). "
        "Continue and respond in this same conversation.]"
    )
    # What people see in the thread. The reason is coolton's own note to itself and goes
    # only into the prompt above.
    banner = ":alarm_clock: _done waiting, coolton is picking this back up_"

    from agent.active_runs import is_run_active
    if is_run_active(channel_id, thread_ts):
        # Same rule agent.background_jobs_poller._notify_finished follows: a
        # turn already running on this thread picks the wait-over prompt up
        # as a steering message on its next tool call instead of racing a
        # second turn against it.
        from agent.steering_store import queue_steering_message
        queue_steering_message(channel_id, thread_ts, prompt, user_id="", message_ts="", owner=wait["user_id"])
        return

    from agent.background_jobs_poller import AUTOMATED_USER_ID, _dispatch_wake, _wake_executor
    _wake_executor.submit(_dispatch_wake, channel_id, thread_ts, AUTOMATED_USER_ID, banner, prompt, wait["user_id"])


def end_waits_early(channel_id: str, thread_ts: str, because: str) -> bool:
    """Fire this conversation's pending waits now, telling coolton `because`.
    Returns whether there were any."""
    with wait_tasks_lock:
        ids = [
            w["id"] for w in _load_waits()["waits"]
            if not w.get("fired") and w["channel_id"] == channel_id and w["thread_ts"] == (thread_ts or "")
        ]
    for wait_id in ids:
        if _scheduler is not None:
            try:
                _scheduler.remove_job(f"wait:{wait_id}")
            except Exception:
                pass
        _fire_wait(wait_id, early_because=because)
    return bool(ids)


def waits_in(channel_id: str, thread_ts: str | None) -> list[dict]:
    """This conversation's pending waits (thread_ts None: anywhere in the channel), for !status."""
    with wait_tasks_lock:
        return [dict(w) for w in _load_waits()["waits"] if not w.get("fired") and w["channel_id"] == channel_id
                and (thread_ts is None or w["thread_ts"] == (thread_ts or ""))]


def create_wait(user_id: str, channel_id: str, thread_ts: str, reason: str, seconds: int) -> str:
    """Schedule a one-off wake-up of this exact conversation. Returns the
    wait id, or an "Error: ..." string."""
    if seconds <= 0:
        return "Error: seconds must be positive."
    if seconds > MAX_WAIT_SECONDS:
        hours = MAX_WAIT_SECONDS // 3600
        return (
            f"Error: max wait is {MAX_WAIT_SECONDS}s (~{hours}h). For a longer one-time delay use "
            f"schedule_reminder_tool; for anything recurring use create_scheduled_task_tool."
        )
    if not reason or not reason.strip():
        return "Error: reason is required."

    wait_id = str(uuid.uuid4())[:8]
    wait = {
        "id": wait_id,
        "user_id": user_id,
        "channel_id": channel_id,
        "thread_ts": thread_ts or "",
        "reason": reason.strip(),
        "seconds": seconds,
        "fire_at": time.time() + seconds,
        "fired": False,
    }
    with wait_tasks_lock:
        data = _load_waits()
        _prune_fired_waits(data)
        data["waits"].append(wait)
        _save_waits(data)
    _add_wait_job(wait)
    return wait_id


def start_scheduler(app):
    global _scheduler
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
    except ImportError:
        logger.warning("APScheduler not installed — reminders disabled")
        return

    slack_bot_token = os.environ.get("SLACK_BOT_TOKEN")
    if not slack_bot_token:
        logger.warning("SLACK_BOT_TOKEN not set — reminders disabled")
        return

    _scheduler = BackgroundScheduler()

    def check_reminders():
        import requests
        due = _get_due_reminders()
        for reminder in due:
            try:
                resp = requests.post(
                    "https://slack.com/api/chat.postMessage",
                    json={
                        "channel": reminder["user_id"],
                        "text": f":alarm_clock: *Reminder:* {reminder['text']}",
                    },
                    headers={
                        "Authorization": f"Bearer {slack_bot_token}",
                        "Content-Type": "application/json",
                    },
                    timeout=20,
                )
                res_json = resp.json()
                if not res_json.get("ok"):
                    logger.error("Failed to send reminder %s: %s", reminder["id"], res_json.get("error", "unknown"))
                    _record_reminder_failure(reminder["id"], res_json.get("error", "unknown"))
                    continue
                _mark_sent(reminder["id"])
                logger.info("Sent reminder %s to user %s", reminder["id"], reminder["user_id"])
            except Exception as e:
                logger.error("Failed to send reminder %s: %s", reminder["id"], e)
                _record_reminder_failure(reminder["id"], type(e).__name__)

    def check_token_rotation():
        try:
            from agent.token_rotation import check_and_rotate

            check_and_rotate()
        except Exception:
            logger.exception("Token rotation check failed")

    def refresh_fallback_cache_job():
        try:
            from agent.provider_probe import refresh_fallback_cache

            refresh_fallback_cache()
        except Exception:
            logger.exception("Fallback cache background refresh failed")

    def refresh_mcp_health_job():
        try:
            from agent.mcp_health import refresh_mcp_health

            refresh_mcp_health()
        except Exception:
            logger.exception("MCP health background check failed")

    def poll_background_jobs_job():
        try:
            from agent.background_jobs_poller import poll_background_jobs

            poll_background_jobs()
        except Exception:
            logger.exception("Background job polling failed")

    def poll_pr_watch_job():
        try:
            from agent.pr_watch import poll_prs

            poll_prs()
        except Exception:
            logger.exception("Pull request polling failed")

    def poll_rfc_tags_job():
        # RFC 2i: refresh the agent rule tags of every channel coolton is in (Slack sends no
        # topic events for channels the bot itself isn't in) and leave any tagged
        # no-agents-as-members.
        try:
            from agent.rfc_tags import poll_memberships

            left = poll_memberships()
            if left:
                logger.info("RFC 2i poll: left %d channel(s) tagged no-agents-as-members", left)
        except Exception:
            logger.exception("RFC 2i tag poll failed")

    _scheduler.add_job(check_reminders, "interval", seconds=30, id="check_reminders")
    _scheduler.add_job(poll_background_jobs_job, "interval", seconds=5, id="poll_background_jobs")
    _scheduler.add_job(check_token_rotation, "interval", seconds=15 * 60, id="check_token_rotation")
    from agent.pr_watch import POLL_INTERVAL_SECONDS as PR_POLL_SECONDS
    _scheduler.add_job(poll_pr_watch_job, "interval", seconds=PR_POLL_SECONDS, id="poll_pr_watch")
    # Runs once immediately (next_run_time=now) so the cache is warm from
    # process start, then every REFRESH_INTERVAL_SECONDS after that — see
    # agent/fallback_cache.py and agent/provider_probe.py for why.
    from datetime import datetime as _datetime
    from agent.fallback_cache import REFRESH_INTERVAL_SECONDS
    _scheduler.add_job(
        refresh_fallback_cache_job, "interval", seconds=REFRESH_INTERVAL_SECONDS,
        id="refresh_fallback_cache", next_run_time=_datetime.now(),
    )
    from agent.mcp_health import REFRESH_INTERVAL_SECONDS as MCP_HEALTH_INTERVAL_SECONDS
    _scheduler.add_job(
        refresh_mcp_health_job, "interval", seconds=MCP_HEALTH_INTERVAL_SECONDS,
        id="refresh_mcp_health", next_run_time=_datetime.now(),
    )
    _scheduler.add_job(
        poll_rfc_tags_job, "interval", seconds=10 * 60, id="poll_rfc_tags", next_run_time=_datetime.now(),
    )

    def maintenance_tick_job():
        # The weekly maintenance run (agent.maintenance): starts once due and HCAI is up.
        try:
            from agent.maintenance import tick

            tick()
        except Exception:
            logger.exception("Maintenance check failed")

    from agent.maintenance import CHECK_EVERY_SECONDS as MAINTENANCE_CHECK_SECONDS
    _scheduler.add_job(maintenance_tick_job, "interval", seconds=MAINTENANCE_CHECK_SECONDS, id="maintenance_tick")
    _scheduler.start()
    _sync_cron_jobs()
    _sync_wait_jobs()
    logger.info("Reminder scheduler started")
