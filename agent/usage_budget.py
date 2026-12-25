"""Per-person daily budgets: model tokens and sandbox time.

coolton is free to use, paid for by one person, so nobody gets to burn through it all.
Each person (the requester, or whoever a scheduled task runs for) gets, per UTC day:

- a token budget (COOLTON_DAILY_TOKEN_BUDGET, default 3,000,000). Tokens are counted as
  roughly what they cost: input read from the prompt cache counts a tenth, everything
  else in full. Turns on a person's own model (BYOK) don't count.
- a sandbox budget in minutes (COOLTON_DAILY_SANDBOX_MINUTES, default 180): the time a
  sandbox runs between being resumed and paused, charged to the turn's requester.
- a voice clip budget in minutes (COOLTON_DAILY_TRANSCRIBE_MINUTES, default 30): the length
  of voice and video clips coolton has Deepgram transcribe (agent.voice_clips), charged to
  whoever posted the clip. Clips Slack already transcribed cost nothing.

0 turns a budget off. Admins (COOLTON_ADMIN_USER_IDS) and runs with no person behind
them have none. A turn that starts over its token budget is refused (OverBudget, its
message is shown as is); a sandbox can't be started once the sandbox budget is used.
A turn already running finishes, so one turn can go a little over.

Recorded from agent.agent._run_provider_chain (every model attempt, failed ones too,
since they cost the same) and agent.sandbox_helpers (each pause). Shown by `!usage`,
in App Home and in web settings (summary()).
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from agent.json_file import load_json, save_json

BUDGET_FILE = "usage_budget.json"
DEFAULT_TOKEN_BUDGET = 3_000_000
DEFAULT_SANDBOX_MINUTES = 180
DEFAULT_TRANSCRIBE_MINUTES = 30
CACHE_READ_WEIGHT = 0.1

_lock = threading.Lock()
_USER_RE = re.compile(r"^[UW][A-Z0-9]+$")


class OverBudget(Exception):
    """A turn refused because its person's daily budget is used up; str() is for them."""


def _limit(env: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(env, default)))
    except ValueError:
        return default


def token_budget() -> int:
    return _limit("COOLTON_DAILY_TOKEN_BUDGET", DEFAULT_TOKEN_BUDGET)


def sandbox_budget_seconds() -> int:
    return _limit("COOLTON_DAILY_SANDBOX_MINUTES", DEFAULT_SANDBOX_MINUTES) * 60


def transcribe_budget_seconds() -> int:
    return _limit("COOLTON_DAILY_TRANSCRIBE_MINUTES", DEFAULT_TRANSCRIBE_MINUTES) * 60


def person_of(deps) -> str:
    """Whose budget a run uses: the person a scheduled task runs for, else the requester."""
    return getattr(deps, "on_behalf_of", "") or getattr(deps, "user_id", "") or ""


def is_limited(user_id: str) -> bool:
    from agent.admin_alerts import is_admin

    return bool(user_id and _USER_RE.match(user_id)) and not is_admin(user_id)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _entry(data: dict, user_id: str) -> dict:
    entry = data.get(user_id)
    if not isinstance(entry, dict) or entry.get("day") != _today():
        entry = {"day": _today(), "tokens": 0, "sandbox_seconds": 0.0}
    entry.setdefault("transcribe_seconds", 0.0)
    return entry


def weighted_tokens(usage) -> int:
    """A RunUsage's tokens, weighted by roughly what they cost."""
    cache_read = getattr(usage, "cache_read_tokens", 0) or 0
    fresh_input = max(0, (getattr(usage, "input_tokens", 0) or 0) - cache_read)
    return int(fresh_input + cache_read * CACHE_READ_WEIGHT + (getattr(usage, "output_tokens", 0) or 0))


def _add(user_id: str, tokens: int = 0, sandbox_seconds: float = 0.0, transcribe_seconds: float = 0.0) -> None:
    if not user_id or (tokens <= 0 and sandbox_seconds <= 0 and transcribe_seconds <= 0):
        return
    with _lock:
        data = load_json(BUDGET_FILE)
        entry = _entry(data, user_id)
        entry["tokens"] += tokens
        entry["sandbox_seconds"] = round(entry["sandbox_seconds"] + sandbox_seconds, 1)
        entry["transcribe_seconds"] = round(entry["transcribe_seconds"] + transcribe_seconds, 1)
        data[user_id] = entry
        today = _today()
        data = {uid: e for uid, e in data.items() if isinstance(e, dict) and e.get("day") == today}
        save_json(BUDGET_FILE, data)


def record_tokens(deps, usage, provider_name: str) -> None:
    if provider_name == "byok" or usage is None:
        return
    _add(person_of(deps), tokens=weighted_tokens(usage))


def record_user_tokens(user_id: str, usage) -> None:
    """Charge a model call made outside a turn (a !btw answer, agent.btw) to `user_id`."""
    if usage is not None:
        _add(user_id, tokens=weighted_tokens(usage))


def over_token_budget(user_id: str) -> bool:
    """Whether `user_id` has used today's token budget (never true for anyone unlimited)."""
    budget = token_budget()
    return bool(budget) and is_limited(user_id) and used(user_id)["tokens"] >= budget


def record_sandbox(user_id: str, seconds: float) -> None:
    _add(user_id, sandbox_seconds=seconds)


def record_transcribe(user_id: str, seconds: float) -> None:
    _add(user_id, transcribe_seconds=seconds)


def transcribe_refusal(user_id: str, seconds: float) -> str:
    """Why a clip of `seconds` posted by `user_id` can't be transcribed now, or ""."""
    budget = transcribe_budget_seconds()
    if not budget or not is_limited(user_id):
        return ""
    if used(user_id)["transcribe_seconds"] + seconds > budget:
        return f"today's voice clip budget for this person ({budget // 60} min) is used up"
    return ""


def used(user_id: str) -> dict:
    with _lock:
        return dict(_entry(load_json(BUDGET_FILE), user_id))


def _resets_in() -> str:
    now = datetime.now(timezone.utc)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    minutes = int((midnight - now).total_seconds() // 60)
    return f"{minutes // 60}h {minutes % 60}m"


def check_turn(deps) -> None:
    """Raise OverBudget if this run's person has used today's token budget."""
    user_id = person_of(deps)
    budget = token_budget()
    if not budget or not is_limited(user_id):
        return
    if used(user_id)["tokens"] >= budget:
        from agent.byok_store import get_text_endpoint_id

        spent = (f"you've used today's coolton budget ({budget:,} tokens). it resets at midnight UTC, "
                 f"in {_resets_in()}.")
        if not get_text_endpoint_id(user_id):
            raise OverBudget(f"{spent} you can keep going now with your own model: add one under "
                             "\"Your models\" in coolton's Home tab or web settings.")
        # Their own model, and only it, answers (deps.byok_only: agent.agent._resolve_provider_order
        # drops coolton's providers, so a failing endpoint doesn't fall through to them). A
        # [!WITH:tag] turn leaves BYOK out, and an automated or someone else's run has no
        # BYOK of theirs in its chain, so those would run on coolton's providers: refused.
        if getattr(deps, "provider_tag_filter", None):
            raise OverBudget(f"{spent} [!WITH:...] picks coolton's own models; leave it out and your "
                             "own model answers.")
        if getattr(deps, "user_id", "") != user_id:
            raise OverBudget(f"{spent} only turns you start yourself can run on your own model until then.")
        deps.byok_only = True


def sandbox_refusal(user_id: str) -> str:
    """Why `user_id` can't start a sandbox now, or "" if they can."""
    budget = sandbox_budget_seconds()
    if not budget or not is_limited(user_id):
        return ""
    if used(user_id)["sandbox_seconds"] >= budget:
        return (f"today's sandbox time for this person ({budget // 60} minutes) is used up; it resets "
                f"at midnight UTC, in {_resets_in()}. Tell them, and do the task without the sandbox if you can.")
    return ""


def summary(user_id: str) -> dict:
    """Today's use against the budgets, for !usage, App Home and web settings."""
    entry = used(user_id)
    limited = is_limited(user_id)
    return {
        "limited": limited,
        "tokens": entry["tokens"],
        "token_budget": token_budget() if limited else 0,
        "sandbox_minutes": round(entry["sandbox_seconds"] / 60, 1),
        "sandbox_budget_minutes": sandbox_budget_seconds() // 60 if limited else 0,
        "transcribe_minutes": round(entry["transcribe_seconds"] / 60, 1),
        "transcribe_budget_minutes": transcribe_budget_seconds() // 60 if limited else 0,
        "resets_in": _resets_in(),
    }


def summary_text(user_id: str) -> str:
    s = summary(user_id)
    tokens = f"{s['tokens']:,}" + (f" of {s['token_budget']:,}" if s["token_budget"] else "")
    sandbox = f"{s['sandbox_minutes']:g}" + (f" of {s['sandbox_budget_minutes']}" if s["sandbox_budget_minutes"] else "")
    clips = f"{s['transcribe_minutes']:g}" + (
        f" of {s['transcribe_budget_minutes']}" if s["transcribe_budget_minutes"] else "")
    lines = ["*your coolton usage today*", f"• model tokens: {tokens}", f"• sandbox minutes: {sandbox}",
             f"• voice clip minutes: {clips}"]
    if s["limited"]:
        lines.append(f"resets at midnight UTC, in {s['resets_in']}. turns on your own model (BYOK) don't count.")
    else:
        lines.append("you have no daily limit.")
    return "\n".join(lines)


# Sandbox time: which person each running thread sandbox is charged to, and since when.
_sandbox_payer: dict[tuple[str, str], str] = {}
_running_since: dict[tuple[str, str], float] = {}
# When each running sandbox was last connected to: E2B pauses it on its own
# SANDBOX_TIMEOUT_SECONDS after that (when coolton's own pause failed, say), so it's
# never charged past then.
_last_connected: dict[tuple[str, str], float] = {}


def _lapse_seconds() -> float:
    from agent.sandbox_helpers import SANDBOX_TIMEOUT_SECONDS

    return SANDBOX_TIMEOUT_SECONDS


def sandbox_lapsed(channel_id: str, thread_ts: str) -> bool:
    """Whether E2B has paused this thread's sandbox on its own by now, though coolton
    still counts it as running."""
    with _lock:
        last = _last_connected.get((channel_id, thread_ts))
    return last is not None and time.monotonic() - last > _lapse_seconds()


def set_sandbox_payer(channel_id: str, thread_ts: str, user_id: str) -> None:
    with _lock:
        _sandbox_payer[(channel_id, thread_ts)] = user_id


def sandbox_payer(channel_id: str, thread_ts: str) -> str:
    with _lock:
        return _sandbox_payer.get((channel_id, thread_ts), "")


def sandbox_started(channel_id: str, thread_ts: str) -> None:
    """The thread's sandbox was connected to (or created). One that lapsed meanwhile is
    charged up to when E2B paused it, and its clock starts again."""
    key = (channel_id, thread_ts)
    now, lapse = time.monotonic(), _lapse_seconds()
    charge = 0.0
    with _lock:
        started, last = _running_since.get(key), _last_connected.get(key)
        if started is not None and last is not None and now - last > lapse:
            charge, started = last + lapse - started, None
        if started is None:
            _running_since[key] = now
        _last_connected[key] = now
        payer = _sandbox_payer.get(key, "")
    if charge > 0 and payer:
        record_sandbox(payer, charge)


def sandbox_stopped(channel_id: str, thread_ts: str) -> None:
    key = (channel_id, thread_ts)
    with _lock:
        started = _running_since.pop(key, None)
        last = _last_connected.pop(key, None)
        payer = _sandbox_payer.get(key, "")
    if started is not None and payer:
        end = time.monotonic()
        if last is not None:
            end = min(end, last + _lapse_seconds())
        record_sandbox(payer, max(0.0, end - started))
