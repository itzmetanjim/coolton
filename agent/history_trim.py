"""Keep a turn's growing request inside the model's context window.

Observational memory (agent.observational_memory) fits a thread's history to each model
before it's tried, but a turn's own messages stay whole however big they get, and they
grow with every tool call. A long turn (or one that falls back mid-way, from a 400k-token
model to a 131k one) could outgrow the window, so the request failed and so did every
smaller fallback after it.

trim_to_window runs before each model request (through RequestOnlyHistory, like
agent.image_cap): when the request is near the window, older tool outputs are cut
down to their start, oldest first, until it fits. The newest messages always stay whole,
and only what's sent changes: the stored history keeps everything.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelRequest, ToolReturnPart

logger = logging.getLogger(__name__)

FILL_FRACTION = 0.85  # leave room for the reply
KEEP_RECENT_MESSAGES = 6
MIN_TRIM_CHARS = 2_000
KEEP_CHARS = 600


@dataclass
class RequestOnlyHistory(AbstractCapability[Any]):
    """Run `processor(ctx, messages)` on what each model request sends, and only that.

    pydantic-ai's ProcessHistory writes the processed messages back into the run's history,
    so whatever it cuts would end up in result.all_messages() and in the stored thread
    history for good. Here the processed copy replaces request_context.messages in
    before_model_request, which is request-only, and the run's history stays whole.
    """

    processor: Callable[[RunContext, list], list]

    async def before_model_request(self, ctx: RunContext, request_context):
        request_context.messages = list(self.processor(ctx, list(request_context.messages)))
        return request_context

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None


def _note(removed: int) -> str:
    return (f"\n…[{removed:,} more characters of this output were cut to fit this model's context window; "
            "run the tool again (or read the file) if you need them]")


def _content_text(content) -> str | None:
    return content if isinstance(content, str) else None


def trim_to_window(ctx: RunContext, messages: list) -> list:
    # Annotated: pydantic-ai passes the run context only to a processor that declares it.
    deps = ctx.deps
    window = getattr(deps, "model_context_window", 0) or 0
    if not window or len(messages) <= KEEP_RECENT_MESSAGES:
        return messages
    from agent.observational_memory import _CHARS_PER_TOKEN, _estimate_tokens

    budget = int(window * FILL_FRACTION) - (getattr(deps, "model_request_overhead", 0) or 0)
    over = _estimate_tokens(messages) - budget
    if over <= 0:
        return messages
    trimmed = list(messages)
    saved_chars = 0
    for mi in range(len(trimmed) - KEEP_RECENT_MESSAGES):
        message = trimmed[mi]
        if not isinstance(message, ModelRequest):
            continue
        parts = list(message.parts)
        changed = False
        for pi, part in enumerate(parts):
            text = _content_text(getattr(part, "content", None)) if isinstance(part, ToolReturnPart) else None
            if text is None or len(text) < MIN_TRIM_CHARS:
                continue
            removed = len(text) - KEEP_CHARS
            parts[pi] = replace(part, content=text[:KEEP_CHARS] + _note(removed))
            saved_chars += removed
            changed = True
            if saved_chars // _CHARS_PER_TOKEN >= over:
                break
        if changed:
            trimmed[mi] = replace(message, parts=parts)
        if saved_chars // _CHARS_PER_TOKEN >= over:
            break
    if saved_chars:
        logger.info("Trimmed ~%d tokens of older tool output to fit a %d-token window",
                    saved_chars // _CHARS_PER_TOKEN, window)
    return trimmed
