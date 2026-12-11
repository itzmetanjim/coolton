"""App Home preference controls (agent.user_prefs)."""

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
