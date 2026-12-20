"""Vote and Close buttons on coolton's polls (agent.polls)."""

import logging

logger = logging.getLogger(__name__)


def _say(client, body: dict, text: str) -> None:
    channel = (body.get("channel") or {}).get("id")
    user = (body.get("user") or {}).get("id")
    message = body.get("message") or {}
    if channel and user:
        try:
            client.chat_postEphemeral(channel=channel, user=user, text=text,
                                      thread_ts=message.get("thread_ts") or None)
        except Exception:
            logger.exception("Couldn't answer a poll click")


def handle_poll_vote(ack, body: dict, client) -> None:
    ack()
    from agent.ban_store import is_banned
    from agent.polls import refresh_message, vote

    user_id = (body.get("user") or {}).get("id", "")
    value = ((body.get("actions") or [{}])[0].get("value") or "")
    poll_id, _, option = value.partition(":")
    if not user_id or is_banned(user_id) or not option.isdigit():
        return
    message_ts = (body.get("message") or {}).get("ts", "")
    poll, error = vote(poll_id, int(option), user_id, message_ts)
    if error:
        _say(client, body, error)
        return
    refresh_message(client, poll)


def handle_poll_close(ack, body: dict, client) -> None:
    ack()
    from agent.polls import close, refresh_message

    user_id = (body.get("user") or {}).get("id", "")
    poll_id = ((body.get("actions") or [{}])[0].get("value") or "")
    poll, error = close(poll_id, user_id)
    if error:
        _say(client, body, error.removeprefix("Error: "))
        return
    refresh_message(client, poll)
