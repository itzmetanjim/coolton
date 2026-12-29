import os
import requests
from agent.slack_api_url import SLACK_API


def list_channel_threads(channel_id: str, limit: int = 10, user_token: str | None = None) -> str:
    """List recent threads in a Slack channel.

    Fetches recent messages (a window scaled to `limit`, since thread parents are
    sparse among all messages) and identifies those that are thread parents (have
    replies). Returns thread info with reply counts.

    Args:
        channel_id: Slack channel ID to list threads from.
        limit: Maximum number of threads to return (default 10).
        user_token: Slack user token for API calls.

    Returns:
        Formatted list of threads, or an error message.
    """
    token = user_token or os.environ.get("SLACK_USER_TOKEN")
    if not token:
        return "Error: SLACK_USER_TOKEN not configured."

    limit = max(1, min(limit, 100))
    # Thread parents are a minority of messages, so search a window several times
    # wider than `limit` — clamped to Slack's per-request max of 200.
    fetch_limit = min(max(limit * 5, 50), 200)

    try:
        url = f"{SLACK_API}/conversations.history"
        headers = {"Authorization": f"Bearer {token}"}

        resp = requests.get(
            url,
            headers=headers,
            params={"channel": channel_id, "limit": fetch_limit},
            timeout=10,
        )
        data = resp.json()
        if not data.get("ok"):
            return f"Slack API error: {data}"

        messages = data.get("messages", [])
        from agent.rfc_tags import ignored_text

        # An aside parent (`##`, `;;`, `aside ##`) is never read, so it isn't listed either.
        thread_parents = [m for m in messages
                          if int(m.get("reply_count", 0)) > 0 and not ignored_text(m.get("text") or "")]

        if not thread_parents:
            return "No threads found in this channel."

        result = []
        for msg in thread_parents[:limit]:
            user = msg.get("user", "unknown")
            text = msg.get("text", "")[:120]
            replies = msg.get("reply_count", 0)
            ts = msg.get("ts", "")
            result.append(f"• <@{user}> ({replies} replies): _{text}_ — `{ts}`")

        return f"*Recent threads in <#{channel_id}>:*\n" + "\n".join(result)

    except Exception as e:
        return f"Error listing threads: {str(e)}"
