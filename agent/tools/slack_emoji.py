"""Custom Slack emoji: fetch an existing one's image, and add new ones (upload an image,
or alias an existing name).

Slack's Web API has no public method for this — admin.emoji.add exists but
is undocumented and workspace-admin-only. Routes through the same open Hack
Club community proxy gorkie uses instead of reimplementing that workaround.
Optional: no-ops with a clear error if EMOJI_PROXY_TOKEN isn't set.
"""

import os
import re
import threading
import time

import requests

EMOJI_PROXY_URL = "https://hackclub-slack-emoji-proxy.vercel.app/api/emoji"
_NAME_RE = re.compile(r"^[a-z0-9_+-]+$")
_REQUEST_TIMEOUT_SECONDS = 30

# emoji.list returns every custom emoji in the workspace (tens of thousands on Hack Club's),
# so it's fetched once every few minutes, not per lookup.
_LIST_TTL_SECONDS = 10 * 60
_list_lock = threading.Lock()
_list_cache: dict = {"at": 0.0, "emoji": {}}
_MAX_EMOJI_BYTES = 10 * 1024 * 1024


def _emoji_list(client) -> dict:
    with _list_lock:
        if time.time() - _list_cache["at"] < _LIST_TTL_SECONDS and _list_cache["emoji"]:
            return _list_cache["emoji"]
    emoji = client.emoji_list().get("emoji") or {}
    with _list_lock:
        _list_cache.update(at=time.time(), emoji=emoji)
    return emoji


def fetch_emoji(client, channel_id: str, thread_ts: str, name: str) -> str:
    """Download a custom emoji's own image into the thread's sandbox (following aliases),
    so an edit starts from the real source instead of a redrawn lookalike."""
    name = (name or "").strip().strip(":").lower()
    if not _NAME_RE.match(name):
        return "Error: give the emoji's name without colons, e.g. `party-parrot`."
    try:
        emoji = _emoji_list(client)
    except Exception as e:
        return f"Error listing the workspace's emoji: {e}"
    asked = name
    url, seen = emoji.get(name), {name}
    while isinstance(url, str) and url.startswith("alias:"):
        target = url[len("alias:"):]
        if target in seen:
            break
        seen.add(target)
        url = emoji.get(target)
        name = target
    if not isinstance(url, str) or not url.startswith("https://"):
        return (f"Error: no custom emoji called :{name}: here. A standard emoji (like :tada:) isn't a "
                "custom one; get its image from an emoji set instead (e.g. Twemoji or Noto on GitHub).")
    try:
        response = requests.get(url, timeout=_REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
    except Exception as e:
        return f"Error downloading :{name}:'s image: {e}"
    if len(response.content) > _MAX_EMOJI_BYTES:
        return f"Error: :{name}:'s image is over 10 MB."
    ext = url.rsplit(".", 1)[-1].split("?")[0].lower()
    ext = ext if ext in ("png", "gif", "jpg", "jpeg", "webp") else "png"
    path = f"/home/user/emoji/{name}.{ext}"
    from agent.sandbox_helpers import get_or_create_sandbox

    try:
        sandbox, _ = get_or_create_sandbox(channel_id, thread_ts)
        sandbox.files.write(path, response.content)
    except Exception as e:
        return f"Error saving :{name}: to the sandbox: {e}"
    animated = ext == "gif"
    alias_note = f" (:{asked}: is an alias of :{name}:.)" if name != asked else ""
    return (f"Saved :{name}:'s image to {path} ({len(response.content) // 1024} KB, "
            f"{'an animated GIF: edit every frame' if animated else ext}).{alias_note}")


def upload_emoji(channel_id: str, thread_ts: str, name: str, path: str = "", alias_for: str = "") -> str:
    token = os.environ.get("EMOJI_PROXY_TOKEN")
    if not token:
        return "Error: emoji upload is not configured. Set EMOJI_PROXY_TOKEN to enable it."

    name = (name or "").strip().lower()
    if not _NAME_RE.match(name):
        return (
            "Error: emoji names are lowercase letters, numbers, dashes, and underscores "
            "only, no spaces or colons."
        )
    if bool(path) == bool(alias_for):
        return "Error: pass exactly one of path (to upload a new image) or alias_for (an existing emoji name)."

    headers = {"Authorization": f"Bearer {token}"}
    try:
        if alias_for:
            response = requests.post(
                f"{EMOJI_PROXY_URL}/alias",
                headers={**headers, "Content-Type": "application/json"},
                json={"name": name, "alias_for": alias_for},
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        else:
            from agent.sandbox_helpers import get_or_create_sandbox
            sandbox, _ = get_or_create_sandbox(channel_id, thread_ts)
            from agent.sandbox_helpers import read_capped
            content = read_capped(sandbox, path, 10 * 1024 * 1024)
            filename = path.rsplit("/", 1)[-1] or name
            response = requests.post(
                f"{EMOJI_PROXY_URL}/upload",
                headers=headers,
                files={"file": (filename, content)},
                data={"name": name},
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
    except Exception as e:
        return f"Error {'aliasing' if alias_for else 'uploading'} emoji: {e}"

    if not response.ok:
        kind = "alias" if alias_for else "upload"
        return f"Emoji {kind} failed ({response.status_code}): {response.text[:300]}"
    return f"Added :{name}:."
