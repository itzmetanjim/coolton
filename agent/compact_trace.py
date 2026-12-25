"""The compact thinking trace: a few named steps instead of a row per tool call.

The detailed trace (agent.plan_block) gives every tool call and reasoning chunk its own
row with its input and output, which a long turn turns into dozens of rows. In the compact
one (chosen per person, agent.user_prefs) a turn is a handful of steps. The model's
mid-turn narration (which still posts as usual) says what it's about to do, so each one
starts a step named after it; actions before the first narration go in a step named after
the first of them. Each step lists one bulleted line per action, saying what it's for in
words (a tool's display name and what it was about, or the `description` the model gave a
command), never the tool's own name or a command's text. Only these rows change: the model
row, "Responding" and the error row are the same in both, and so is the rest of the plan
block's life (agent.plan_block's finalize, complete and error).

When the plan block streams (agent.plan_block.PlanStream), Slack appends each update's
details to what it already shows, so a step's lines only ever grow: a repeat isn't shown
again (no ×N) and steps aren't reused past MAX_STEPS.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

MAX_STEPS = 8
# A streamed plan can't rename a step and clear its lines, so it gets more of them.
MAX_STREAMED_STEPS = 30
MAX_ACTIONS = 32
MAX_TITLE = 60
MAX_ACTION = 90

# The argument that says what an action was about, in order of preference. A command's
# text isn't one: it says how, not what for (its `description` does).
_SUBJECT_ARGS = ("query", "url", "path", "file_path", "pattern", "name", "skill_name",
                 "channel", "channel_id", "user", "user_id", "emoji", "title", "task")
# Arguments where the model says in its own words what the call is for.
_PURPOSE_ARGS = ("description", "reason")
# Characters that would turn into formatting (the streamed details are Markdown) or noise.
_NOISE = re.compile(r"[\x00-\x1f\x7f<>`*|~]")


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


def _clean(text: str) -> str:
    return " ".join(_NOISE.sub(" ", str(text)).split())


def _readable(display: str) -> str:
    """A display name that is still a tool's own name ("Slack: slack_search_public",
    "Read skill tool") in words."""
    if display.startswith("Slack: "):
        name = display.removeprefix("Slack: ").removeprefix("slack_").replace("_", " ")
        return f"Slack: {name}"
    from agent.plan_block import TOOL_DISPLAY_NAMES

    if display in TOOL_DISPLAY_NAMES.values():  # already words ("Looking for a tool")
        return display
    return re.sub(r"\s+tool$", "", display, flags=re.IGNORECASE)


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def action_label(display: str, args) -> str:
    """"Searching the web: slack agent blocks", from the tool's display name and the
    argument that says what it was about, or "Installing the dependencies" when the model
    said what the call is for (secrets redacted, cut to one short line)."""
    from agent.redact import redact

    purpose = subject = ""
    if isinstance(args, dict):
        purpose = next((v for k in _PURPOSE_ARGS if isinstance(v := args.get(k), str) and v.strip()), "")
        for key in _SUBJECT_ARGS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                subject = os.path.basename(value.rstrip("/")) if key in ("path", "file_path") else value
                break
    if purpose:
        label = _sentence(_clean(redact(purpose, context="compact trace")))
    else:
        display = _readable(display)
        subject = _clean(redact(subject, context="compact trace"))
        label = f"{display}: {subject}" if subject else display
    return _one_line(label, MAX_ACTION)


def _add_action(actions: list, label: str, streamed: bool = False) -> list:
    if streamed:  # lines already sent can't change: a repeat isn't shown again
        if (actions and actions[-1] == label) or len(actions) >= MAX_ACTIONS:
            return actions
        return [*actions, label]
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


def _streamed(deps) -> bool:
    return getattr(deps, "plan_stream", None) is not None


def _new_step(trace: CompactTrace, title: str, streamed: bool = False) -> Step:
    current = trace.steps[-1] if trace.steps else None
    if current is not None and len(trace.steps) >= (MAX_STREAMED_STEPS if streamed else MAX_STEPS):
        # Out of rows: the last one carries on under the new name.
        current.title, current.actions = title, []
        current.started_at = time.time()
        return current
    step = Step(task_id=f"step_{len(trace.steps) + 1}_{int(time.time() * 1000)}", title=title)
    trace.steps.append(step)
    return step


def bullet_list(lines: list) -> dict:
    """Slack rich text for a bulleted list of `lines`."""
    return {"type": "rich_text", "elements": [{
        "type": "rich_text_list", "style": "bullet", "indent": 0,
        "elements": [{"type": "rich_text_section", "elements": [{"type": "text", "text": line}]}
                     for line in lines],
    }]}


def _sync(deps, step: Step) -> None:
    task: dict = {
        "task_id": step.task_id,
        "title": step.title,
        "status": "in_progress" if step.open_calls or step is _trace(deps).steps[-1] else "complete",
    }
    # A step named after its one action doesn't list it again under itself.
    if step.actions and step.actions != [step.title]:
        task["details"] = bullet_list(step.actions)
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
    _sync(deps, _new_step(trace, title, _streamed(deps)))


def start_call(deps, call_id: str, display: str, args) -> None:
    trace = _trace(deps)
    label = action_label(display, args)
    streamed = _streamed(deps)
    step = trace.steps[-1] if trace.steps else _new_step(trace, _one_line(label, MAX_TITLE), streamed)
    step.actions = _add_action(step.actions, label, streamed)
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
