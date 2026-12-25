"""A Slack user's own timezone, for times that mean something to them.

get_datetime answered in UTC only and scheduled tasks defaulted to UTC, so "remind me
every morning at 9" fired at 9 UTC wherever the person was. The requester's timezone
comes from their Slack profile (users.info `tz`, an IANA name), cached for a few hours.
"""

from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_TTL_SECONDS = 6 * 60 * 60
_lock = threading.Lock()
_cache: dict[str, tuple[float, str]] = {}


def timezone_of(user_id: str, client=None) -> str:
    """The IANA timezone in `user_id`'s Slack profile, or "" if unknown."""
    if not user_id or not user_id.startswith(("U", "W")):
        return ""
    now = time.time()
    with _lock:
        cached = _cache.get(user_id)
        if cached and now - cached[0] < _TTL_SECONDS:
            return cached[1]
    tz = ""
    try:
        if client is None:
            from slack_sdk import WebClient

            token = os.environ.get("SLACK_BOT_TOKEN")
            if not token:
                return ""
            client = WebClient(token=token)
        tz = (client.users_info(user=user_id).get("user") or {}).get("tz") or ""
    except Exception:
        # Not cached: one rate-limited or failed lookup mustn't pin them to UTC for hours.
        logger.info("Couldn't look up %s's timezone", user_id, exc_info=True)
        return ""
    if tz:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(tz)  # raises for a name this system doesn't know
        except Exception:
            logger.info("Unknown timezone %r for %s", tz, user_id)
            tz = ""
    with _lock:
        _cache[user_id] = (now, tz)
    return tz
