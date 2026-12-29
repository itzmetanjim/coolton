"""Agent-callable feedback about coolton itself.

For a bug report, praise or request made in conversation, with no reply to put the
feedback buttons under (listeners/views/feedback_builder.py).
"""

from agent.admin_alerts import notify_admin

_DM_INTERVAL_SECONDS = 5 * 60
_EMOJI = {
    "bug": ":lady_beetle:",
    "praise": ":tada:",
    "suggestion": ":bulb:",
    "other": ":speech_balloon:",
}


def submit_feedback(user_id: str, channel_id: str, kind: str, body: str) -> str:
    kind = (kind or "").strip().lower()
    if kind not in _EMOJI:
        return f"Error: kind must be one of {', '.join(sorted(_EMOJI))}."
    if not body or not body.strip():
        return "Error: body is required."

    text = (
        f"{_EMOJI[kind]} *Agent-submitted feedback ({kind})* "
        f"from <@{user_id}> in `{channel_id}`:\n{body.strip()}"
    )
    # Every piece is kept (feedback.json); the DM is at most one per person every few
    # minutes, so nobody can flood the maintainer through this tool.
    from agent.feedback_store import record_submitted

    record_submitted(user_id, channel_id, kind, body.strip())
    notify_admin(text, dedupe_key=f"feedback:{user_id}", min_interval_seconds=_DM_INTERVAL_SECONDS)
    return f"Logged {kind} feedback. Thanks!"
