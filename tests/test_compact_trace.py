"""agent.compact_trace: a few named steps, one line per action, for people who chose it."""

from types import SimpleNamespace

import pytest

from agent import compact_trace, user_prefs


def _deps():
    return SimpleNamespace(plan_tasks={}, compact_trace=None, trace_style="compact")


def _lines(task):
    """A step's bulleted action lines."""
    details = task.get("details")
    if not details:
        return []
    (bullets,) = details["elements"]
    assert bullets["type"] == "rich_text_list" and bullets["style"] == "bullet"
    return [item["elements"][0]["text"] for item in bullets["elements"]]


def _rows(deps):
    return [(t["title"], t["status"], "\n".join(_lines(t))) for t in deps.plan_tasks.values()]


def test_actions_before_any_narration_get_a_step_named_after_the_first():
    deps = _deps()
    compact_trace.start_call(deps, "c1", "Searching the web", {"query": "slack plan block"})
    # Named after its one action, so it doesn't list it again.
    assert _rows(deps) == [("Searching the web: slack plan block", "in_progress", "")]
    compact_trace.end_call(deps, "c1")
    # Narration says what comes next: it starts a step, it doesn't rename the earlier one.
    compact_trace.narrate(deps, "looking up how plan blocks work\nmore text")
    assert [r[:2] for r in _rows(deps)] == [("Searching the web: slack plan block", "complete"),
                                            ("looking up how plan blocks work", "in_progress")]


def test_repeats_collapse_and_new_narration_starts_a_new_step():
    deps = _deps()
    compact_trace.narrate(deps, "reading the code")
    for i in range(3):
        compact_trace.start_call(deps, f"r{i}", "Reading a file", {"path": "/home/user/app/main.py"})
        compact_trace.end_call(deps, f"r{i}")
    compact_trace.narrate(deps, "running the tests")
    compact_trace.start_call(deps, "t", "Running command in sandbox", {"command": "pytest -q"})
    rows = _rows(deps)
    assert rows[0] == ("reading the code", "complete", "Reading a file: main.py ×3")
    # A command's text isn't shown: it says how, not what for.
    assert rows[1] == ("running the tests", "in_progress", "Running command in sandbox")


def test_an_action_is_described_by_what_its_for_not_by_the_tool():
    label = compact_trace.action_label
    assert label("Running command in sandbox", {"command": "npm ci", "description": "installing the dependencies"}) \
        == "Installing the dependencies"
    assert label("Waiting", {"seconds": 30, "reason": "the build to finish"}) == "The build to finish"
    # Names that are still a tool's own name read as words.
    assert label("Slack: slack_search_public", {"query": "launch"}) == "Slack: search public: launch"
    assert label("Read skill tool", {"name": "pdf"}) == "Read skill: pdf"
    # A display name that's already words keeps its last word, even when it's "tool".
    assert label("Looking for a tool", {"queries": ["x"]}) == "Looking for a tool"
    # Nothing that would turn into Markdown formatting in a streamed plan.
    assert label("Searching the web", {"query": "*bold* `code` <@U1>"}) == "Searching the web: bold code @U1"


def test_a_streamed_steps_lines_only_grow():
    """Slack appends a streamed task's details, so a step's lines can't be rewritten: a
    repeat isn't shown again and a step isn't reused past MAX_STEPS."""
    deps = _deps()
    deps.plan_stream = object()
    compact_trace.narrate(deps, "reading the code")
    seen = []
    for i, path in enumerate(["a.py", "a.py", "b.py", "a.py"]):
        compact_trace.start_call(deps, f"r{i}", "Reading a file", {"path": path})
        compact_trace.end_call(deps, f"r{i}")
        lines = _lines(list(deps.plan_tasks.values())[0])
        assert lines[:len(seen)] == seen
        seen = lines
    assert seen == ["Reading a file: a.py", "Reading a file: b.py", "Reading a file: a.py"]
    for i in range(compact_trace.MAX_STEPS + 3):
        compact_trace.narrate(deps, f"step {i}")
    assert len(deps.plan_tasks) == compact_trace.MAX_STEPS + 4


def test_steps_stop_at_the_cap():
    deps = _deps()
    for i in range(compact_trace.MAX_STEPS + 3):
        compact_trace.narrate(deps, f"step {i}")
    assert len(deps.plan_tasks) == compact_trace.MAX_STEPS
    assert list(deps.plan_tasks.values())[-1]["title"] == f"step {compact_trace.MAX_STEPS + 2}"


def test_secrets_stay_out_of_action_lines(monkeypatch):
    monkeypatch.setattr("agent.redact.redact", lambda text, context="": text.replace("sk-live-123", "[redacted]"))
    label = compact_trace.action_label("Running a command", {"command": "curl -H 'Authorization: sk-live-123' x"})
    assert "sk-live-123" not in label


def test_plan_hooks_give_a_compact_turn_steps_not_a_row_per_call(monkeypatch):
    import asyncio
    from unittest.mock import Mock

    from agent import plan_block

    hooks = plan_block.build_plan_hooks()
    hook = lambda name: hooks._registry[name][0].func  # noqa: E731
    deps = SimpleNamespace(client=Mock(), channel_id="C1", thread_ts="1.1", user_id="U1", plan_ts="9.9",
                           plan_tasks={}, plan_earlier_ts=[], model_used="", run_started_at=0.0,
                           trace_style="compact", compact_trace=None)
    ctx = SimpleNamespace(deps=deps, messages=[])

    async def run():
        for i in range(2):
            call = SimpleNamespace(tool_name="web_search_tool", tool_call_id=f"c{i}")
            await hook("before_tool_execute")(ctx, call=call, tool_def=None, args={"query": "q"})
            await hook("after_tool_execute")(ctx, call=call, tool_def=None, args={"query": "q"}, result="r")

    asyncio.run(run())
    assert len(deps.plan_tasks) == 1
    (task,) = deps.plan_tasks.values()
    assert _lines(task)[-1].endswith(": q ×2")
    assert "output" not in task


def test_the_setting_is_per_person_and_checked(tmp_path, monkeypatch):
    monkeypatch.setattr("agent.json_file.DATA_DIR", str(tmp_path), raising=False)
    store = {}
    monkeypatch.setattr(user_prefs, "load_json", lambda name: store.get(name, {}))
    monkeypatch.setattr(user_prefs, "save_json", lambda name, data: store.__setitem__(name, data))
    assert user_prefs.trace_style("U1") == "detailed"
    user_prefs.set_pref("U1", "trace_style", "compact")
    assert user_prefs.trace_style("U1") == "compact" and user_prefs.trace_style("U2") == "detailed"
    with pytest.raises(ValueError):
        user_prefs.set_pref("U1", "trace_style", "fancy")
    user_prefs.set_pref("U1", "trace_style", "detailed")
    assert store[user_prefs.PREFS_FILE] == {}
