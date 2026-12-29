"""Slack's Web API base URL: SLACK_API_URL when set (a proxy, as app.py's Bolt client uses), else slack.com."""

import os

SLACK_API = os.environ.get("SLACK_API_URL", "https://slack.com/api").rstrip("/")
