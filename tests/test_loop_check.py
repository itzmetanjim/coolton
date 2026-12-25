"""agent.loop_check: a separate model checks a long run for going in circles."""

from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent import loop_check
from agent.stop_store import HaltRun


class _NowExecutor:
    """Runs a submitted check at once, so its verdict is ready at the next tool call."""

    def submit(self, fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future


@pytest.fixture
def verdicts(monkeypatch):
    """The verdicts the checker gives, in order; and what it was shown."""
    monkeypatch.setattr(loop_check, "CHECK_EVERY", 3)
    monkeypatch.setattr(loop_check, "_executor", _NowExecutor())
    queue, asked = [], []

    def ask(task, transcript):
        asked.append(task)
        looping = queue.pop(0)
        return looping, "it keeps running the same failing build", None

    monkeypatch.setattr(loop_check, "_ask", ask)
    monkeypatch.setattr("agent.usage_budget.record_user_tokens", lambda *a, **k: None)
    return SimpleNamespace(queue=queue, asked=asked)


def _ctx():
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    deps = SimpleNamespace(loop_watch=None, halted_messages=None, user_id="U1", on_behalf_of="")
    return SimpleNamespace(deps=deps, messages=[ModelRequest(parts=[UserPromptPart(content="build a tui")])])


def _calls(ctx, n, **kwargs):
    return [loop_check.after_tool_call(ctx, **kwargs) for _ in range(n)]


def test_its_checked_every_so_many_calls_and_a_long_run_that_isnt_looping_carries_on(verdicts):
    verdicts.queue.extend([False, False, False])
    ctx = _ctx()
    assert _calls(ctx, 9) == [None] * 9
    assert verdicts.asked == ["build a tui"] * 3


def test_looping_gets_a_note_first_and_stops_the_turn_the_second_time(verdicts):
    verdicts.queue.extend([True, True])
    ctx = _ctx()
    notes = _calls(ctx, 4)
    assert notes[:3] == [None] * 3
    assert "stuck in a loop" in notes[3] and "same failing build" in notes[3]
    _calls(ctx, 2)
    with pytest.raises(HaltRun) as stopped:
        loop_check.after_tool_call(ctx)
    assert str(stopped.value).startswith(loop_check.HALT_PREFIX)
    assert ctx.deps.halted_messages == ctx.messages  # what it got done is kept


def test_a_not_looping_verdict_in_between_starts_the_count_again(verdicts):
    verdicts.queue.extend([True, False, True])
    ctx = _ctx()
    notes = [n for n in _calls(ctx, 10) if n]
    assert len(notes) == 2 and all("stuck in a loop" in n for n in notes)


def test_a_subagent_is_told_to_report_instead_of_being_stopped(verdicts):
    verdicts.queue.extend([True, True])
    ctx = _ctx()
    notes = [n for n in _calls(ctx, 7, is_subagent=True) if n]
    assert "write your report now" in notes[-1]


def test_a_failed_check_doesnt_count_as_looping(verdicts, monkeypatch):
    def broken(task, transcript):
        raise RuntimeError("provider down")

    monkeypatch.setattr(loop_check, "_ask", broken)
    assert _calls(_ctx(), 10) == [None] * 10


def test_a_looping_turn_is_actually_stopped_through_the_tool_hooks(verdicts, monkeypatch):
    """HaltRun raised from the after-tool hook ends a real pydantic-ai run."""
    from unittest.mock import Mock

    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import UsageLimits

    from agent.plan_block import build_plan_hooks

    monkeypatch.setattr("agent.plan_block.take_steering_messages", lambda *a, **k: [])
    verdicts.queue.extend([True, True, True])
    calls = []

    def build(attempt: int) -> str:
        calls.append(attempt)
        return "failed"

    def model(messages, info):
        return ModelResponse(parts=[ToolCallPart("build", {"attempt": 1})])

    agent = Agent(FunctionModel(model), tools=[build], capabilities=[build_plan_hooks()])
    deps = SimpleNamespace(client=Mock(), channel_id="C1", thread_ts="1.1", user_id="U1", on_behalf_of="",
                           plan_ts=None, plan_tasks={}, run_started_at=0.0, loop_watch=None,
                           halted_messages=None, last_attempt_messages=None, turn_guard=None)
    monkeypatch.setattr("agent.turn_guard.guard_of", lambda d: SimpleNamespace(
        used_personal_tools=False, used_admin_rights=False, steered_by_other=""))
    with pytest.raises(HaltRun):
        agent.run_sync("build it", deps=deps, usage_limits=UsageLimits(request_limit=None))
    assert len(calls) == 7  # a note after the 4th call, stopped after the 7th
    assert deps.halted_messages


def test_the_checker_keeps_a_model_off_costly_cache_upstreams(monkeypatch):
    """Upstreams that charge more for a cached prompt (OpenRouter provider.ignore, forwarded by HCAI)
    applies to the loop check's call too."""
    import importlib

    import pydantic_ai
    from pydantic_ai.usage import RunUsage

    sent = []

    class FakeAgent:
        def __init__(self, model, output_type=None, **k):
            self.output_type = output_type

        def run_sync(self, *a, model_settings=None, **k):
            sent.append(model_settings)
            output = self.output_type(looping=False, reason="steady progress")
            return type("R", (), {"output": output, "usage": RunUsage()})()

    chain = importlib.import_module("agent.agent")
    monkeypatch.setattr(chain, "usable_chain_configs", lambda: [{"model": "dsv4.1", "openrouter_routing": True}])
    monkeypatch.setattr("agent.upstream_prices.ignored_upstreams", lambda model: ["ornn/fp8"])
    monkeypatch.setattr(chain, "chain_model", lambda config: config["model"])
    monkeypatch.setattr(pydantic_ai, "Agent", FakeAgent)
    assert loop_check._ask("build a tui", "step 1")[0] is False
    assert sent[0]["extra_body"] == {"provider": {"ignore": ["ornn/fp8"]}}


def test_a_warning_that_lands_on_a_screenshot_reaches_the_next_text_result(verdicts, monkeypatch):
    from agent.plan_block import fold_into_result

    monkeypatch.setattr("agent.plan_block.take_steering_messages", lambda *a, **k: [])
    verdicts.queue.extend([True])
    ctx = _ctx()
    ctx.deps.channel_id, ctx.deps.thread_ts = "C1", "1.1"
    for _ in range(3):
        assert fold_into_result(ctx, "ok") == "ok"
    screenshot = {"image": "..."}
    assert fold_into_result(ctx, screenshot) is screenshot  # the verdict lands here: it can't carry text
    assert ctx.deps.loop_watch.strikes == 1
    assert "stuck in a loop" in fold_into_result(ctx, "search results")  # so the next text result does
    assert fold_into_result(ctx, "more") == "more"  # once


def test_a_subagent_warning_that_lands_on_a_screenshot_is_kept_too(verdicts):
    verdicts.queue.extend([True])
    ctx = _ctx()
    assert [loop_check.note_for_result(ctx, "ok", is_subagent=True) for _ in range(3)] == [None] * 3
    assert loop_check.note_for_result(ctx, {"image": "..."}, is_subagent=True) is None
    assert "stuck in a loop" in loop_check.note_for_result(ctx, "text", is_subagent=True)
