"""Canvases and lists coolton created, and who for. A new one is shared nowhere, so the
usual file rule (agent.slack_access) would refuse to edit it even right after creating
it. Its creator's conversation and the person who asked for it can keep using it."""

from __future__ import annotations

import logging
import re
import threading
import time

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

CREATED_SLACK_FILES_FILE = "created_slack_files.json"

_lock = threading.Lock()
_ID_FIELD = re.compile(r"""(?:canvas_id|list_id|file_id)['"]?\s*[:=]\s*['"]?(F[A-Z0-9]{6,})""")
_ID_IN_URL = re.compile(r"/(?:docs|lists)\\?/T[A-Z0-9]+\\?/(F[A-Z0-9]{6,})")


# How new a file has to be to count as the one a create call just made.
_JUST_CREATED_SECONDS = 600


def created_file_id(result) -> str | None:
    """The new file's id in a create tool's result, whatever shape that came back in.

    The result echoes what was asked for (a list's name comes before its id), so text
    the requester chose can hold an id too: every id in it is only a candidate, and the
    newest one Slack says coolton itself made in the last few minutes is it (a file coolton
    made a minute ago for someone else can be named too, but it's older than this one)."""
    text = str(result)
    candidates = dict.fromkeys(m.group(1) for regex in (_ID_IN_URL, _ID_FIELD) for m in regex.finditer(text))
    made = [(created, file_id) for file_id in candidates
            if (created := _just_made_by_coolton(file_id)) is not None]
    return max(made)[1] if made else None


def _just_made_by_coolton(file_id: str) -> float | None:
    """When coolton made `file_id`, if it did in the last _JUST_CREATED_SECONDS."""
    import os

    from agent.slack_access import fetch_file_info

    own = {os.environ.get("COOLTON_USER_ID"), os.environ.get("COOLTON_BOT_ID")} - {None, ""}
    token = os.environ.get("SLACK_USER_TOKEN") or os.environ.get("SLACK_BOT_TOKEN", "")
    if not own or not token:
        return None
    info, _ = fetch_file_info(file_id, token)
    if not info or info.get("user") not in own:
        return None
    try:
        created = float(info.get("created") or 0)
    except (TypeError, ValueError):
        return None
    return created if time.time() - created < _JUST_CREATED_SECONDS else None


def remember(file_id: str, channel_id: str, user_id: str) -> None:
    with _lock:
        files = load_json(CREATED_SLACK_FILES_FILE)
        files[file_id] = {"channel_id": channel_id, "user_id": user_id, "created_at": time.time()}
        save_json(CREATED_SLACK_FILES_FILE, files)


# A Slack conversation id. Anything else (the web app's shared "web") is a pseudo-channel
# many people's conversations have in common, so it says nothing about who may use a file.
_SLACK_CONVERSATION = re.compile(r"^[CDG][A-Z0-9]+$")


def created_for(file_id: str, channel_id: str, user_id: str) -> bool:
    """Whether coolton created this file in `channel_id` (a Slack conversation) or for `user_id`."""
    entry = load_json(CREATED_SLACK_FILES_FILE).get(file_id)
    if not entry:
        return False
    same_channel = bool(channel_id and _SLACK_CONVERSATION.match(channel_id) and entry.get("channel_id") == channel_id)
    return same_channel or bool(user_id and entry.get("user_id") == user_id)
