"""App Home preference controls (agent.user_prefs), and the admin's feature guide resync."""

import logging

from slack_bolt import Ack, BoltContext

from agent.user_prefs import set_pref

logger = logging.getLogger(__name__)


def handle_trace_style_select(ack: Ack, body: dict, context: BoltContext):
    ack()
    try:
        value = body["actions"][0]["selected_option"]["value"]
        set_pref(context.user_id, "trace_style", value)
    except Exception:
        logger.exception("Couldn't save the thinking trace setting")


def handle_tips_select(ack: Ack, body: dict, context: BoltContext):
    ack()
    try:
        value = body["actions"][0]["selected_option"]["value"]
        set_pref(context.user_id, "tips", value)
    except Exception:
        logger.exception("Couldn't save the usage tips setting")


def handle_feature_guide_resync(ack: Ack, body: dict, client, context: BoltContext):
    """An admin's "Resync feature guide" button: re-upload the guide canvas now, and DM
    them how it went (agent.feature_guide_canvas)."""
    ack()
    from agent.admin_alerts import is_admin

    user_id = context.user_id
    if not is_admin(user_id):
        return
    from agent.feature_guide_canvas import start_background_sync

    def report(result: str) -> None:
        client.chat_postMessage(channel=user_id, text=f"feature guide resync: {result}")

    start_background_sync(client, force=True, on_done=report)


def handle_maintenance_run_now(ack: Ack, body: dict, client, context: BoltContext):
    """The maintainer's "Run maintenance now" button: start the weekly maintenance run in
    their DM (agent.maintenance), if HCAI is up; DM them either way."""
    ack()
    from agent.admin_alerts import MAINTAINER_ID

    user_id = context.user_id
    if not user_id or user_id != MAINTAINER_ID:
        return
    from agent import maintenance

    up, why = maintenance.hcai_up()
    result = maintenance.start(reason="run now") if up else f"not started: {why}. It only runs while HCAI is up."
    client.chat_postMessage(channel=user_id, text=f"maintenance run: {result}")
