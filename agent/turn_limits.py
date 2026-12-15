"""How many model requests one run may make, and the wrap-up note before the limit.

pydantic-ai stops a run at 50 requests by default (UsageLimits.request_limit) and coolton
never set its own, so a long piece of work died at its 50th step with UsageLimitExceeded,
which then fell through every other provider as if the model had failed. A turn now gets
TURN_REQUEST_LIMIT and a subagent SUBAGENT_REQUEST_LIMIT; WRAP_UP_MARGIN requests before
the limit, the next tool result carries a note telling the model to finish with what it
has (agent.plan_block's after_tool hook), so it answers instead of being cut off. If it
still reaches the limit, the turn ends at once with a plain message (agent.turn_errors),
and its progress is kept so "continue" picks up there (listeners.events.turn).
"""

from __future__ import annotations

TURN_REQUEST_LIMIT = 120
SUBAGENT_REQUEST_LIMIT = 60
WRAP_UP_MARGIN = 8


def usage_limits(is_subagent: bool):
    from pydantic_ai.usage import UsageLimits

    return UsageLimits(request_limit=SUBAGENT_REQUEST_LIMIT if is_subagent else TURN_REQUEST_LIMIT)


def wrap_up_note(ctx) -> str | None:
    """The note to fold into this tool result once the run is near its request limit, once
    per run (None otherwise)."""
    deps = ctx.deps
    is_subagent = getattr(deps, "parent_deps", None) is not None
    limit = SUBAGENT_REQUEST_LIMIT if is_subagent else TURN_REQUEST_LIMIT
    usage = getattr(ctx, "usage", None)
    requests = getattr(usage, "requests", 0) or 0
    if requests < limit - WRAP_UP_MARGIN or getattr(deps, "wrap_up_noted", False):
        return None
    deps.wrap_up_noted = True
    if is_subagent:
        return (f"[SYSTEM: you've used {requests} of the {limit} steps you're allowed. Stop starting new "
                "work and write your report now, with what you have: say plainly what's done and what "
                "isn't under Open questions.]")
    return (f"[SYSTEM: you've used {requests} of the {limit} steps this turn allows. Stop starting new "
            "work: finish with what you have now, say plainly what's done and what isn't, and tell "
            "them that saying \"continue\" picks the rest up in a new turn.]")
