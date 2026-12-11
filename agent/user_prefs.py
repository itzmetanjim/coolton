"""Per-person display preferences, set in App Home or the web settings.

trace_style: how a turn's progress is shown.
- "detailed" (the default): every tool call and reasoning step is its own row, with its
  input and output.
- "compact": a few named steps, each listing one line per action (repeats shown as ×N),
  no inputs, outputs or reasoning (agent.compact_trace).
"""

from __future__ import annotations

import threading

from agent.json_file import load_json, save_json

PREFS_FILE = "user_prefs.json"
TRACE_STYLES = ("detailed", "compact")
_DEFAULTS = {"trace_style": "detailed"}
_lock = threading.Lock()


def get_pref(user_id: str, key: str) -> str:
    with _lock:
        return (load_json(PREFS_FILE).get(user_id) or {}).get(key, _DEFAULTS.get(key, ""))


def set_pref(user_id: str, key: str, value: str) -> None:
    if key == "trace_style" and value not in TRACE_STYLES:
        raise ValueError(f"trace_style must be one of {', '.join(TRACE_STYLES)}")
    with _lock:
        data = load_json(PREFS_FILE)
        prefs = data.setdefault(user_id, {})
        if value == _DEFAULTS.get(key):
            prefs.pop(key, None)
        else:
            prefs[key] = value
        if not prefs:
            data.pop(user_id, None)
        save_json(PREFS_FILE, data)


def trace_style(user_id: str) -> str:
    style = get_pref(user_id, "trace_style") if user_id else "detailed"
    return style if style in TRACE_STYLES else "detailed"
