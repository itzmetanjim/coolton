"""The compact thinking trace: a few named steps instead of a row per tool call.

The detailed trace (agent.plan_block) gives every tool call and reasoning chunk its own
row with its input and output, which a long turn turns into dozens of rows. In the compact
one (chosen per person, agent.user_prefs) a turn is a handful of steps. The model's
mid-turn narration (which still posts as usual) says what it's about to do, so each one
starts a step named after it; actions before the first narration go in a step named after
the first of them. Each step lists one short
line per action, a repeat shown as ×N. Only these rows change: the model row, "Responding"
and the error row are the same in both, and so is the rest of the plan block's life
(agent.plan_block's finalize, complete and error).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

MAX_STEPS = 8
MAX_ACTIONS = 32
MAX_TITLE = 60
MAX_ACTION = 90

# The argument that says what an action was about, in order of preference.
_SUBJECT_ARGS = ("query", "command", "url", "path", "file_path", "pattern", "name", "skill_name",
                 "channel", "channel_id", "user", "user_id", "emoji", "title", "task")


@dataclass
class Step:
    task_id: str
    title: str
    actions: list = field(default_factory=list)
    open_calls: set = field(default_factory=set)
    started_at: float = field(default_factory=time.time)


@dataclass
class CompactTrace:
    steps: list = field(default_factory=list)
    calls: dict = field(default_factory=dict)  # tool call id -> Step


def _one_line(text: str, limit: int) -> str:
    text = " ".join(str(text).split()).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def action_label(display: str, args) -> str:
    """"Searching the web: slack agent blocks", from the tool's display name and the
    argument that says what it was about (secrets redacted, cut to one short line)."""
    from agent.redact import redact

    subject = ""
    if isinstance(args, dict):
        for key in _SUBJECT_ARGS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                subject = os.path.basename(value.rstrip("/")) if key in ("path", "file_path") else value
                break
    label = f"{display}: {redact(subject, context='compact trace')}" if subject else display
    return _one_line(label, MAX_ACTION)


def _add_action(actions: list, label: str) -> list:
    if actions:
        last = actions[-1]
        base, _, count = last.rpartition(" ×")
        if last == label:
            return [*actions[:-1], f"{label} ×2"]
        if base == label and count.isdigit():
            return [*actions[:-1], f"{label} ×{int(count) + 1}"]
    return [*actions, label][-MAX_ACTIONS:]


def _trace(deps) -> CompactTrace:
    if getattr(deps, "compact_trace", None) is None:
        deps.compact_trace = CompactTrace()
    return deps.compact_trace


def _new_step(trace: CompactTrace, title: str) -> Step:
    current = trace.steps[-1] if trace.steps else None
    if current is not None and len(trace.steps) >= MAX_STEPS:
        # Out of rows: the last one carries on under the new name.
        current.title, current.actions = title, []
        current.started_at = time.time()
        return current
    step = Step(task_id=f"step_{len(trace.steps) + 1}_{int(time.time() * 1000)}", title=title)
    trace.steps.append(step)
    return step


def _sync(deps, step: Step) -> None:
    from agent.plan_block import _rich_text

    task: dict = {
        "task_id": step.task_id,
        "title": step.title,
        "status": "in_progress" if step.open_calls or step is _trace(deps).steps[-1] else "complete",
    }
    # A step named after its one action doesn't list it again under itself.
    if step.actions and step.actions != [step.title]:
        task["details"] = _rich_text("\n".join(step.actions))
    deps.plan_tasks[step.task_id] = task
    for other in _trace(deps).steps:
        if other is not step and not other.open_calls and other.task_id in deps.plan_tasks:
            deps.plan_tasks[other.task_id]["status"] = "complete"


def narrate(deps, text: str) -> None:
    """The model said what it's doing: that names the step its next actions go in."""
    title = _one_line(text.strip().splitlines()[0] if text.strip() else "", MAX_TITLE)
    if not title:
        return
    trace = _trace(deps)
    current = trace.steps[-1] if trace.steps else None
    if current is not None and current.title == title:
        return
    _sync(deps, _new_step(trace, title))


def start_call(deps, call_id: str, display: str, args) -> None:
    trace = _trace(deps)
    label = action_label(display, args)
    step = trace.steps[-1] if trace.steps else _new_step(trace, _one_line(label, MAX_TITLE))
    step.actions = _add_action(step.actions, label)
    step.open_calls.add(call_id)
    trace.calls[call_id] = step
    _sync(deps, step)


def end_call(deps, call_id: str) -> bool:
    """Mark a call finished; False if it isn't one of this trace's."""
    trace = _trace(deps)
    step = trace.calls.pop(call_id, None)
    if step is None:
        return False
    step.open_calls.discard(call_id)
    _sync(deps, step)
    return True
