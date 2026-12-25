"""F83: a turn's busy mark used to expire 6 h after it started, even while the turn ran,
so a long turn got a second turn started alongside it. Marks now expire only when the run
stops beating."""

import asyncio
from types import SimpleNamespace

import pytest

from agent import active_runs


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_000_000.0}
    monkeypatch.setattr(active_runs.time, "time", lambda: now["t"])
    monkeypatch.setattr(active_runs, "_active_since", {})
    monkeypatch.setattr(active_runs, "_last_beat", {})
    return now


def test_a_run_that_keeps_beating_stays_busy_however_long_it_runs(clock):
    started = clock["t"]
    active_runs.mark_run_started("C1", "1.0", started)
    for _ in range(24 * 6):  # a day, beating every 10 minutes
        clock["t"] += 600
        active_runs.heartbeat("C1", "1.0", started)
    assert active_runs.started_at("C1", "1.0") == started
    assert not active_runs.start_unless_active("C1", "1.0", clock["t"])


def test_a_run_that_stops_beating_expires(clock):
    active_runs.mark_run_started("C1", "1.0", clock["t"])
    clock["t"] += active_runs._STALE_AFTER_SECONDS - 1
    assert active_runs.is_run_active("C1", "1.0")
    clock["t"] += 2
    assert not active_runs.is_run_active("C1", "1.0")


def test_a_stale_runs_beat_doesnt_revive_or_extend_the_newer_run(clock):
    old = clock["t"]
    active_runs.mark_run_started("C1", "1.0", old)
    clock["t"] += active_runs._STALE_AFTER_SECONDS + 1
    new = clock["t"]
    assert active_runs.start_unless_active("C1", "1.0", new)
    clock["t"] += active_runs._STALE_AFTER_SECONDS - 10
    active_runs.heartbeat("C1", "1.0", old)  # the old run, still alive after all
    clock["t"] += 20
    assert not active_runs.is_run_active("C1", "1.0")  # the old run's beat counted for nothing


def test_a_long_tool_call_keeps_beating(monkeypatch):
    import importlib

    agent_mod = importlib.import_module("agent.agent")

    beats = []
    monkeypatch.setattr(active_runs, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(active_runs, "heartbeat", lambda c, t, s: beats.append((c, t, s)))
    deps = SimpleNamespace(channel_id="C1", thread_ts="1.0", run_started_at=42.0)

    async def slow_tool():
        await asyncio.sleep(0.1)
        return "done"

    assert asyncio.run(agent_mod._while_beating(deps, slow_tool())) == "done"
    assert len(beats) >= 5 and set(beats) == {("C1", "1.0", 42.0)}
    n = len(beats)
    asyncio.run(asyncio.sleep(0.05))
    assert len(beats) == n  # stopped with the call
