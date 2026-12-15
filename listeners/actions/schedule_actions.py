"""App Home buttons for reminders and scheduled tasks (agent.scheduler) and triggers
(agent.triggers): cancel a reminder or trigger, run now, pause, resume or delete a task. Each refreshes the Home tab after."""

import logging

from slack_bolt import Ack, BoltContext
from slack_sdk import WebClient

logger = logging.getLogger(__name__)


def _act(ack: Ack, body: dict, client: WebClient, context: BoltContext, do) -> None:
    ack()
    user_id = context.user_id
    try:
        result = do(user_id, body["actions"][0]["value"])
        if result.startswith("Error"):
            client.chat_postEphemeral(channel=user_id, user=user_id, text=result)
    except Exception:
        logger.exception("Schedule action failed for %s", user_id)
    from listeners.events.app_home_opened import handle_app_home_opened

    handle_app_home_opened(client, context, {"tab": "home"}, logger)


def handle_reminder_cancel(ack, body, client, context):
    from agent.scheduler import cancel_reminder
    _act(ack, body, client, context, cancel_reminder)


def handle_sched_task_pause(ack, body, client, context):
    from agent.scheduler import pause_scheduled_task
    _act(ack, body, client, context, pause_scheduled_task)


def handle_sched_task_resume(ack, body, client, context):
    from agent.scheduler import resume_scheduled_task
    _act(ack, body, client, context, resume_scheduled_task)


def handle_sched_task_run_now(ack, body, client, context):
    from agent.scheduler import run_scheduled_task_now
    _act(ack, body, client, context, run_scheduled_task_now)


def handle_trigger_cancel(ack, body, client, context):
    from agent.triggers import cancel
    _act(ack, body, client, context, cancel)


def handle_sched_task_delete(ack, body, client, context):
    from agent.scheduler import delete_scheduled_task
    _act(ack, body, client, context, delete_scheduled_task)
