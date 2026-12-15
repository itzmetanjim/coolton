"""Registry of Slack "code channels" — see agent.tools.code_channel.

A code channel is treated as ONE coolton conversation at the whole-channel
level: every message in it (outside a thread) is answered as if coolton were
mentioned, and replies go to the channel rather than a thread. That
conversation is keyed exactly the way every other conversation in this repo
is keyed — (channel_id, thread_ts) — using CODE_CHANNEL_THREAD_TS ("") as the
thread_ts. That empty string round-trips fine through thread_context.store's
"channel_id:thread_ts" string keys and is also falsy, which is what makes
posting-site code naturally treat it as "channel level, no thread" with a
plain `or None`.

Same shape as agent.leave_thread_store: a module-level lock, a tolerant
_load (missing file, corrupt JSON, or a JSON value that isn't even a dict all
degrade to "no code channels" instead of raising), and an atomic write.
"""

import re
import threading
import time
from agent.json_file import load_json, save_json

CODE_CHANNEL_STORE_FILE = "code_channels.json"
CODE_CHANNEL_THREAD_TS = ""

_lock = threading.Lock()

# Origins (channel, ts) of code channels coolton created herself. Slack opens such a
# channel with a "Context from #origin" message quoting the origin, posted as the
# origin's author; coolton's handoff turn already carries that context, so the quote
# isn't answered (a channel someone made from Slack's UI still starts from it).
_linked_origins: set[tuple[str, str]] = set()
_ORIGIN_CONTEXT_RE = re.compile(r"^<https?://[^|>]+/archives/([A-Z0-9]+)/p(\d+)(\d{6})[^|>]*\|Context> from <#")


def _load() -> dict:
    return load_json(CODE_CHANNEL_STORE_FILE)


def _save(data: dict) -> None:
    save_json(CODE_CHANNEL_STORE_FILE, data)


def register_code_channel(
    channel_id: str, name: str, owner_id: str,
    source_channel_id: str, source_thread_ts: str,
) -> None:
    """Record that `channel_id` is a code channel, spawned by `owner_id` out
    of the conversation at (source_channel_id, source_thread_ts)."""
    with _lock:
        data = _load()
        data[channel_id] = {
            "name": name,
            "owner_id": owner_id,
            "source_channel_id": source_channel_id,
            "source_thread_ts": source_thread_ts,
            "created_at": time.time(),
        }
        _save(data)


def is_code_channel(channel_id: str) -> bool:
    with _lock:
        return channel_id in _load()


def unregister_code_channel(channel_id: str) -> None:
    """Forget `channel_id` (it was archived); a mention there later registers it again."""
    with _lock:
        data = _load()
        if data.pop(channel_id, None) is not None:
            _save(data)


def remember_canvas_view(channel_id: str, view_key: str, canvas_id: str, view_id: str, name: str = "") -> None:
    """Record a canvas tab coolton added. Slack keeps no view_key for canvas tabs and
    leaves them out of agents.conversations.listViews, so this is how coolton finds one
    again to update or read it (agent.tools.code_channel_tools)."""
    with _lock:
        data = _load()
        entry = data.get(channel_id)
        if entry is None:
            return
        entry.setdefault("canvas_views", {})[view_key] = {"canvas_id": canvas_id, "view_id": view_id, "name": name}
        _save(data)


def remember_view(channel_id: str, view_key: str, view_type: str, view_id: str, file_id: str, name: str = "") -> None:
    """Record a tab coolton added, with the Slack file holding its content: listViews
    leaves Block Kit and canvas tabs out, so this is how coolton lists and reads them
    (agent.tools.code_channel_tools). Only for a registered code channel."""
    with _lock:
        data = _load()
        entry = data.get(channel_id)
        if entry is None:
            return
        entry.setdefault("views", {})[view_key] = {"type": view_type, "view_id": view_id, "file_id": file_id,
                                                   "name": name}
        _save(data)


def forget_view(channel_id: str, view_key: str) -> None:
    with _lock:
        data = _load()
        views = (data.get(channel_id) or {}).get("views") or {}
        if views.pop(view_key, None) is not None:
            _save(data)


def forget_canvas_view(channel_id: str, view_key: str) -> None:
    with _lock:
        data = _load()
        canvases = (data.get(channel_id) or {}).get("canvas_views") or {}
        if canvases.pop(view_key, None) is not None:
            _save(data)


def views(channel_id: str) -> dict:
    """view_key -> {"type", "view_id", "file_id", "name"} for the tabs coolton added here."""
    with _lock:
        return dict((_load().get(channel_id) or {}).get("views") or {})


def canvas_views(channel_id: str) -> dict:
    """view_key -> {"canvas_id", "view_id", "name"} for the canvas tabs coolton added here."""
    with _lock:
        return dict((_load().get(channel_id) or {}).get("canvas_views") or {})


def expect_origin_context(channel_id: str, message_ts: str) -> None:
    """Note that coolton is creating a code channel linked to this message."""
    _linked_origins.add((channel_id, message_ts))


def is_expected_origin_context(text: str) -> bool:
    """Whether `text` is Slack's "Context from" message for a code channel coolton
    created herself (see _linked_origins)."""
    match = _ORIGIN_CONTEXT_RE.match(text or "")
    return bool(match) and (match[1], f"{match[2]}.{match[3]}") in _linked_origins


# --- pull requests a code channel follows (agent.pr_watch) ------------------------

_PR_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#].*)?$")


def pr_key(pr_url: str) -> str | None:
    """owner/repo#number for a github.com pull request url, else None."""
    match = _PR_URL_RE.match((pr_url or "").strip())
    return f"{match[1]}/{match[2]}#{match[3]}" if match else None


def watch_pr(channel_id: str, pr_url: str, view_key: str = "") -> bool:
    """Start following a pull request a code channel's PR tab shows, so its checks,
    reviews and comments reach the channel by themselves (agent.pr_watch). Watching it
    again keeps what was already seen; a tab (view_key) that now shows another PR stops
    following the one it showed. False if it isn't a github.com PR or the channel isn't
    a code channel."""
    key = pr_key(pr_url)
    if not key:
        return False
    owner_repo, number = key.split("#")
    view_key = view_key or key
    with _lock:
        data = _load()
        entry = data.get(channel_id)
        if entry is None:
            return False
        prs = entry.setdefault("prs", {})
        for other in [k for k, pr in prs.items() if k != key and isinstance(pr, dict)
                      and pr.get("view_key") == view_key]:
            prs.pop(other)
        if key not in prs:
            # The canonical url, not the one given: it goes into Slack links (<url|text>).
            prs[key] = {"url": f"https://github.com/{owner_repo}/pull/{number}", "repo": owner_repo,
                        "number": int(number), "started_at": time.time()}
        prs[key]["view_key"] = view_key
        _save(data)
        return True


def watched_prs() -> list[tuple[str, str, str, dict]]:
    """(channel_id, channel owner_id, pr key, pr state) for every pull request followed."""
    with _lock:
        data = _load()
    return [(channel_id, entry.get("owner_id") or "", key, dict(pr))
            for channel_id, entry in data.items() if isinstance(entry, dict)
            for key, pr in (entry.get("prs") or {}).items() if isinstance(pr, dict)]


def update_pr(channel_id: str, key: str, pr: dict) -> None:
    """Save a followed pull request's state, unless it stopped being followed meanwhile.
    The tab it belongs to (view_key) is kept as stored: set_view may have moved it to
    another tab while the poll ran, and the poll's older copy would undo that."""
    with _lock:
        data = _load()
        prs = (data.get(channel_id) or {}).get("prs") or {}
        if isinstance(prs.get(key), dict):
            prs[key] = {**pr, "view_key": prs[key].get("view_key") or pr.get("view_key") or key}
            _save(data)


def unwatch_pr(channel_id: str, key: str) -> None:
    with _lock:
        data = _load()
        prs = (data.get(channel_id) or {}).get("prs") or {}
        if prs.pop(key, None) is not None:
            _save(data)


def unwatch_view(channel_id: str, view_key: str) -> None:
    """Stop following the pull request a removed PR tab showed."""
    with _lock:
        data = _load()
        prs = (data.get(channel_id) or {}).get("prs") or {}
        gone = [k for k, pr in prs.items() if isinstance(pr, dict) and (pr.get("view_key") or k) == view_key]
        for key in gone:
            prs.pop(key)
        if gone:
            _save(data)


def pr_rollup(channel_id: str) -> str:
    """The pr_status agent.pr_watch last set in this channel."""
    with _lock:
        return str((_load().get(channel_id) or {}).get("pr_rollup") or "")


def save_pr_rollup(channel_id: str, status: str) -> None:
    with _lock:
        data = _load()
        entry = data.get(channel_id)
        if entry is not None and entry.get("pr_rollup") != status:
            entry["pr_rollup"] = status
            _save(data)


def take_pr_wake(channel_id: str, cap: int) -> bool:
    """Count one automatic pull request wake-up in this channel today (UTC), or False
    when it already had `cap` of them."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        data = _load()
        entry = data.get(channel_id)
        if entry is None:
            return False
        wakes = entry.get("pr_wakes") if isinstance(entry.get("pr_wakes"), dict) else {}
        count = wakes.get("count", 0) if wakes.get("day") == today else 0
        if count >= cap:
            return False
        entry["pr_wakes"] = {"day": today, "count": count + 1}
        _save(data)
        return True
