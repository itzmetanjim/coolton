"""The public feature guide canvas, kept in sync with agent.feature_guide.

On startup (app.py, start_background_sync) a background thread renders the guide and,
only when its Markdown changed since the last sync (by hash), brings the canvas up to
date with the bot token:

1. canvases.create the first time (title feature_guide.CANVAS_TITLE), else canvases.edit
   replacing the whole document. A canvas that's gone (canvas_not_found) is created anew.
2. canvases.access.set: Slack has no workspace-wide setting for a canvas, so it's shared
   read-only with a public channel (COOLTON_GUIDE_CHANNEL_ID, default #coolton, the
   policy channel). Anyone in the workspace can open a public channel, and so its canvas.
3. canvases.sections.lookup for each feature's `##` header, so a tip can link straight to
   its section. Slack doesn't document a URL for a canvas section; section_url uses
   `<docs URL>/<team>/<canvas>#<section id>`, which opens the canvas either way.

What it found goes in STATE_FILE (gitignored): the canvas id, the team id, each feature's
section id and the hash it was synced from. Failures are logged and never reach startup.
Syncs are serialized, and one may start at most every MIN_SYNC_INTERVAL seconds (the
admin's "Resync feature guide" App Home button goes through the same gate); section
lookups are spaced to stay inside Slack's per-minute limits, and a `ratelimited` answer
is waited out (its Retry-After) once before giving up.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from agent import feature_guide
from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

STATE_FILE = "feature_guide_canvas.json"
DOCS_BASE_URL = os.environ.get("COOLTON_SLACK_DOCS_URL", "https://hackclub.enterprise.slack.com")
MIN_SYNC_INTERVAL = 120
LOOKUP_SPACING_SECONDS = 1.5  # canvases.sections.lookup is Tier 3 (about 50 a minute)
MAX_RETRY_AFTER = 120

_lock = threading.Lock()
_last_started = 0.0


def guide_channel_id() -> str:
    from agent.policy_consent import POLICY_CHANNEL_ID

    return os.environ.get("COOLTON_GUIDE_CHANNEL_ID", POLICY_CHANNEL_ID).strip()


def load_state() -> dict:
    return load_json(STATE_FILE)


def canvas_url(state: dict | None = None) -> str:
    """The guide canvas's link, or "" before its first sync."""
    state = load_state() if state is None else state
    if not (state.get("canvas_id") and state.get("team_id")):
        return ""
    return f"{DOCS_BASE_URL}/docs/{state['team_id']}/{state['canvas_id']}"


def section_url(feature_id: str, state: dict | None = None) -> str:
    """A link to one feature's section of the guide canvas: the canvas itself when the
    section wasn't found, "" before the canvas exists."""
    state = load_state() if state is None else state
    url = canvas_url(state)
    section = (state.get("sections") or {}).get(feature_id)
    return f"{url}#{section}" if url and section else url


def _workspace_id(client, canvas_id: str) -> str:
    """The workspace id in the canvas's own permalink (/docs/T.../F...). On an org-wide
    install auth.test gives the enterprise id (E...), which makes links that don't open."""
    import re

    try:
        permalink = (client.files_info(file=canvas_id).get("file") or {}).get("permalink") or ""
    except Exception:
        logger.warning("Couldn't read the guide canvas's permalink", exc_info=True)
        return ""
    match = re.search(r"/docs/([A-Z0-9]+)/", permalink)
    return match.group(1) if match else ""


def _call(client, method: str, **params) -> dict:
    """One Slack call, waiting out a `ratelimited` answer once."""
    from slack_sdk.errors import SlackApiError

    for attempt in range(2):
        try:
            return client.api_call(method, json=params).data
        except SlackApiError as e:
            if attempt or (e.response.get("error") if e.response is not None else "") != "ratelimited":
                raise
            retry_after = int((e.response.headers or {}).get("Retry-After", 30))
            time.sleep(min(retry_after, MAX_RETRY_AFTER))
    raise AssertionError("unreachable")


def _error_of(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    try:
        return response.get("error") or ""
    except Exception:
        return ""


def _write_canvas(client, state: dict, markdown: str) -> str:
    """The canvas id after creating or replacing the canvas with `markdown`."""
    content = {"type": "markdown", "markdown": markdown}
    canvas_id = state.get("canvas_id")
    if canvas_id:
        try:
            _call(client, "canvases.edit", canvas_id=canvas_id,
                  changes=[{"operation": "replace", "document_content": content}])
            return canvas_id
        except Exception as e:
            if _error_of(e) != "canvas_not_found":
                raise
            logger.warning("Feature guide canvas %s is gone; creating a new one", canvas_id)
    canvas_id = _call(client, "canvases.create", title=feature_guide.CANVAS_TITLE, document_content=content)["canvas_id"]
    # Saved at once, so a failure later in this sync edits this canvas next time instead
    # of creating another one.
    save_json(STATE_FILE, {**state, "canvas_id": canvas_id, "hash": "", "shared_with": "", "sections": {}})
    return canvas_id


def _share(client, canvas_id: str, state: dict) -> str:
    """The channel the canvas is shared with (read-only) after this sync."""
    channel = guide_channel_id()
    if not channel or state.get("shared_with") == channel:
        return state.get("shared_with") or ""
    try:
        _call(client, "canvases.access.set", canvas_id=canvas_id, access_level="read", channel_ids=[channel])
        return channel
    except Exception:
        logger.exception("Couldn't share the feature guide canvas with %s", channel)
        return state.get("shared_with") or ""


def _lookup_sections(client, canvas_id: str, sleep=time.sleep) -> dict[str, str]:
    sections: dict[str, str] = {}
    for i, feature in enumerate(feature_guide.FEATURES):
        if i:
            sleep(LOOKUP_SPACING_SECONDS)
        try:
            found = _call(client, "canvases.sections.lookup", canvas_id=canvas_id,
                          criteria={"section_types": ["h2"], "contains_text": feature.title}).get("sections") or []
        except Exception:
            logger.exception("Couldn't find the guide section for %s", feature.id)
            continue
        if found:
            if len(found) > 1:
                logger.warning("%d guide sections match %r; linking the first", len(found), feature.title)
            sections[feature.id] = found[0]["id"]
    return sections


def sync(client, *, force: bool = False, sleep=time.sleep) -> str:
    """Bring the canvas up to date. Returns what happened, in a few words."""
    global _last_started
    if not _lock.acquire(blocking=False):
        return "a sync is already running"
    try:
        markdown = feature_guide.render_canvas()
        digest = feature_guide.canvas_hash(markdown)
        state = load_state()
        if not force and state.get("hash") == digest and state.get("canvas_id"):
            return "already up to date"
        now = time.monotonic()
        if _last_started and now - _last_started < MIN_SYNC_INTERVAL:
            return f"synced less than {MIN_SYNC_INTERVAL // 60} minutes ago, try again in a bit"
        _last_started = now

        canvas_id = _write_canvas(client, state, markdown)
        team_id = _workspace_id(client, canvas_id) or state.get("team_id") or ""
        state = {**load_state(), "team_id": team_id, "canvas_id": canvas_id}
        shared_with = _share(client, canvas_id, state)
        sections = _lookup_sections(client, canvas_id, sleep=sleep)
        save_json(STATE_FILE, {"canvas_id": canvas_id, "team_id": team_id, "shared_with": shared_with,
                               "sections": sections, "hash": digest, "synced_at": time.time()})
        missing = len(feature_guide.FEATURES) - len(sections)
        logger.info("Feature guide canvas %s synced (%d sections found, %d missing)", canvas_id, len(sections), missing)
        return "synced" + (f", but {missing} sections weren't found" if missing else "")
    finally:
        _lock.release()


def _sync_logged(client, force: bool) -> str:
    try:
        return sync(client, force=force)
    except Exception as e:
        logger.exception("Feature guide canvas sync failed")
        return f"failed: {_error_of(e) or type(e).__name__}"


def start_background_sync(client, *, force: bool = False, on_done=None) -> threading.Thread:
    """Sync on a daemon thread, so startup (or a button click) never waits on Slack."""
    def run():
        result = _sync_logged(client, force)
        if on_done:
            try:
                on_done(result)
            except Exception:
                logger.exception("Feature guide sync callback failed")

    thread = threading.Thread(target=run, daemon=True, name="feature-guide-sync")
    thread.start()
    return thread
