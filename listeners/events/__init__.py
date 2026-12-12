from slack_bolt import App

from .agent_session_stopped import handle_agent_session_stopped
from .app_home_opened import handle_app_home_opened
from .app_mentioned import handle_app_mentioned
from .message import handle_message
from .policy_membership import handle_member_joined_channel, handle_member_left_channel
from .reactions import handle_reaction_added


def register(app: App):
    app.event("agent_session_stopped")(handle_agent_session_stopped)
    app.event("app_home_opened")(handle_app_home_opened)
    app.event("app_mention")(handle_app_mentioned)
    app.event("message")(handle_message)
    app.event("member_joined_channel")(handle_member_joined_channel)
    app.event("member_left_channel")(handle_member_left_channel)
    app.event("reaction_added")(handle_reaction_added)
    # Subscribed for link unfurls (the app's unfurl domains), which coolton doesn't do yet:
    # acknowledged so Bolt doesn't log every one as an unhandled request.
    app.event("link_shared")(lambda: None)
