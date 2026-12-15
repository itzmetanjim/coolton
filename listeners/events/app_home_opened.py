import logging
import os
from logging import Logger
from urllib.parse import urljoin

from slack_bolt import BoltContext
from slack_sdk import WebClient

from listeners.views.app_home_builder import build_app_home_view
from agent.byok_store import get_user_endpoints, get_text_endpoint_id, get_image_endpoint_id
from listeners.actions.instructions_actions import get_user_instructions
from agent.scheduler import _load_reminders, user_tasks
from agent.admin_alerts import is_admin
from agent.user_prefs import tips_enabled, trace_style
from agent.policy_consent import has_consent, user_is_in_policy_channel, record_consent

logger = logging.getLogger(__name__)


def handle_app_home_opened(client: WebClient, context: BoltContext, event: dict, logger: Logger):
    # With Slack's agent messaging experience (manifest features.agent_view) this event
    # also fires for the DM's Messages tab (and the Tasks tab); only the Home tab shows
    # the view this builds. The DM's suggested prompts come from the manifest.
    if (event or {}).get("tab", "home") != "home":
        return
    try:
        user_id = context.user_id
        install_url = None
        is_connected = False

        if os.environ.get("SLACK_CLIENT_ID") or os.environ.get("SLACK_USER_TOKEN"):
            if context.user_token or os.environ.get("SLACK_USER_TOKEN"):
                is_connected = True
            else:
                redirect_uri = os.environ.get("SLACK_REDIRECT_URI", "")
                install_url = urljoin(redirect_uri, "/slack/install")

        from agent.mcp_server_store import get_user_servers
        mcp_servers = get_user_servers(user_id)

        endpoints = get_user_endpoints(user_id)
        text_ep = get_text_endpoint_id(user_id)
        image_ep = get_image_endpoint_id(user_id)
        has_instructions = bool(get_user_instructions(user_id))
        
        # Load user's reminders
        all_reminders = _load_reminders().get("reminders", [])
        user_reminders = [r for r in all_reminders if r["user_id"] == user_id]

        if user_is_in_policy_channel(client, user_id):
            record_consent(user_id, joined_policy_channel=True)

        view = build_app_home_view(
            install_url=install_url,
            is_connected=is_connected,
            endpoints=endpoints,
            text_endpoint_id=text_ep,
            image_endpoint_id=image_ep,
            has_instructions=has_instructions,
            reminders=user_reminders,
            has_policy_consent=has_consent(user_id),
            mcp_servers=mcp_servers,
            is_admin=is_admin(user_id),
            trace_style=trace_style(user_id),
            tips=tips_enabled(user_id),
            guide_url=_guide_url(),
            usage_text=_usage_text(user_id),
            scheduled_tasks=user_tasks(user_id),
            triggers=_triggers(user_id),
        )
        client.views_publish(user_id=user_id, view=view)
    except Exception as e:
        logger.exception(f"Failed to publish App Home: {e}")


def _guide_url() -> str:
    try:
        from agent.feature_guide_canvas import canvas_url

        return canvas_url()
    except Exception:
        logger.exception("Couldn't read the feature guide canvas link")
        return ""


def _usage_text(user_id: str) -> str:
    try:
        from agent.usage_budget import summary_text

        return summary_text(user_id).replace("*your coolton usage today*", "*Usage today*")
    except Exception:
        logger.exception("Couldn't read %s's usage for App Home", user_id)
        return ""


def _triggers(user_id: str) -> list[dict]:
    try:
        from agent.triggers import user_triggers

        return user_triggers(user_id)
    except Exception:
        logger.exception("Couldn't read %s's triggers for App Home", user_id)
        return []
