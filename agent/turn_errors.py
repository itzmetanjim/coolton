"""What people are told when a turn fails, and what the admin is told.

A failed turn used to post its exception as is: "Something went wrong! (RuntimeError: All
AI providers failed. inception: raw HTTP 429 body: ...)", provider names, raw HTTP bodies
and all. People now get one plain line saying what happened and what to do; the full,
redacted error goes to the logs and, at most once per kind every few minutes, to the
admin's DM (agent.admin_alerts.notify_admin).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

ALL_FAILED = "All AI providers failed"

_RATE_LIMITED = ("429", "rate limit", "rate_limit", "quota", "too many requests", "resourceexhausted")
_OUT_OF_CREDITS = ("402", "insufficient credits", "spending limit", "billing")

_ADMIN_INTERVAL_SECONDS = 10 * 60


def is_step_limit(error: BaseException) -> bool:
    """The turn hit its model-request limit (agent.turn_limits)."""
    from pydantic_ai.exceptions import UsageLimitExceeded

    return isinstance(error, UsageLimitExceeded)


def user_text(error: BaseException) -> str:
    """One plain line for the person whose turn failed."""
    message = str(error)
    from agent.usage_budget import OverBudget

    if isinstance(error, OverBudget):
        return f":hourglass: {message}"
    if is_step_limit(error):
        return (":warning: this took more steps than coolton takes in one turn, so it stopped here. "
                "say \"continue\" and it picks up where it got to.")
    if ALL_FAILED in message:
        lowered = message.lower()
        if any(s in lowered for s in _OUT_OF_CREDITS):
            why = "they're out of credits or rate-limited"
        elif any(s in lowered for s in _RATE_LIMITED):
            why = "they're all rate-limited or down"
        else:
            why = "none of them answered"
        return (f":warning: coolton couldn't reach any of its AI models ({why}). "
                "try again in a few minutes.")
    return (f":warning: something went wrong on coolton's side ({type(error).__name__}), so this turn "
            "stopped. it's been reported; try again, and if it keeps happening, say so.")


def report(error: BaseException, channel_id: str = "", thread_ts: str = "") -> None:
    """Log the full error and tell the admin (deduplicated per kind of error). Never raises."""
    from agent.redact import redact

    detail = redact(str(error), context="turn error")
    kind = "all_failed" if ALL_FAILED in str(error) else type(error).__name__
    from agent.usage_budget import OverBudget

    if is_step_limit(error) or isinstance(error, OverBudget):
        return  # not a fault: the person is told what to do
    try:
        from agent.admin_alerts import notify_admin

        where = f" in <#{channel_id}>" + (f" (thread {thread_ts})" if thread_ts else "") if channel_id else ""
        notify_admin(f":rotating_light: a turn failed{where}: {type(error).__name__}\n```{detail[:2500]}```",
                     dedupe_key=f"turn_error:{kind}", min_interval_seconds=_ADMIN_INTERVAL_SECONDS)
    except Exception:
        logger.exception("Couldn't tell the admin about a failed turn")
