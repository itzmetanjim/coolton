"""Web adapter for the platform-independent agent runtime.

coolton on the web UI is the exact same agent as coolton on Slack: same tools,
same sandbox, same Slack MCP access. This adapter only owns the parts that are
genuinely about WHICH platform, not which conversation — the extra bit of
system prompt telling the model it's on the web, and the CURRENT CONTEXT block.
Everything genuinely Slack-shaped (the Slack MCP toolset, user-registered MCP
servers, display-name lookups) is delegated straight to SlackPlatform, since
none of that is about the current conversation — it's Slack itself, and stays
available on the web exactly as it is on Slack (deps.client is a real Slack
WebClient here too — see agent.deps.AgentDeps).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from agent.platforms.slack import SYSTEM_PROMPT as _SLACK_SYSTEM_PROMPT
from agent.platforms.slack import SlackPlatform

_WEB_PROMPT_PATH = Path(__file__).resolve().parent / "web_prompt.md"

# Appended, not merged in — each platform's own prefix stays byte-stable across
# turns (see agent.platforms.slack's own note on this), so provider prompt
# caching still works per platform.
WEB_SYSTEM_PROMPT = _SLACK_SYSTEM_PROMPT + _WEB_PROMPT_PATH.read_text()


class WebPlatform(SlackPlatform):
    """SlackPlatform with the web's system prompt and CURRENT CONTEXT. The sender tag,
    turn context and toolsets are Slack's: deps.user_id is a real Slack user id (Hack
    Club Auth's slack_id scope), and deps.client a real Slack WebClient."""

    name = "web"

    @property
    def system_prompt(self) -> str:
        return WEB_SYSTEM_PROMPT

    def build_context_prompt(self, deps: Any) -> str:
        return f"""\n## CURRENT CONTEXT
- You are in a conversation on coolton's web UI (coolton.tanjim.org). Conversation id: `{deps.thread_ts}`
- Your user_id (the HUMAN who messaged you): `{deps.user_id}`
- Your own bot user id (this is YOU, not a third party): `{os.environ.get("COOLTON_BOT_ID", "")}`
- Your cooltonUser helper account id (acts on your behalf): `{os.environ.get("COOLTON_USER_ID", "")}`
"""
