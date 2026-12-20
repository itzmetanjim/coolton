import os
import threading
import time

# Channels cooltonUser was last seen in, and when: a big channel's member list is many
# pages, so it's checked at most once an hour per channel, not on every mention.
_CHECK_EVERY_SECONDS = 3600
_seen_in: dict[str, float] = {}
_seen_lock = threading.Lock()


def ensure_coolton_user_in_channel(client, channel_id: str) -> None:
    """Silently ensure cooltonUser is a member of the channel.

    Called whenever coolton is mentioned. Best-effort membership check; if the
    check can't run (e.g. missing channels:read/groups:read) we still invite,
    treating `already_in_channel` (or any failure) as success. Purely a silent
    side-effect: no logging, no Slack message, no errors.
    """
    coolton_user_id = os.environ.get("COOLTON_USER_ID")
    if not coolton_user_id or not channel_id:
        return
    from agent.rfc_tags import join_error

    if join_error(channel_id):  # RFC 2i: never into a channel tagged no-agents-as-members
        return
    with _seen_lock:
        if time.monotonic() - _seen_in.get(channel_id, -_CHECK_EVERY_SECONDS) < _CHECK_EVERY_SECONDS:
            return
    try:
        if not _is_member(client, channel_id, coolton_user_id):
            client.conversations_invite(channel=channel_id, users=coolton_user_id)
        with _seen_lock:
            _seen_in[channel_id] = time.monotonic()
    except Exception:
        pass


def _is_member(client, channel_id: str, coolton_user_id: str) -> bool:
    try:
        cursor = None
        while True:
            resp = client.conversations_members(channel=channel_id, cursor=cursor)
            if not resp.get("ok"):
                return False
            members = resp.get("members", [])
            if coolton_user_id in members:
                return True
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return False
    except Exception:
        return False
