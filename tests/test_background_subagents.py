"""agent.background_subagents: subagents that outlive the turn that started them."""

import threading
from types import SimpleNamespace

import pytest

from agent import background_subagents as bg


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    bg._running.clear()
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "UBANNED")
    yield
    bg._running.clear()


def deps(user="U1", thread="1.1"):
    return SimpleNamespace(channel_id="C1", thread_ts=thread, user_id=user, on_behalf_of="")


def run_now(monkeypatch, output="found it", gate=None):
    """Run the subagent on the test's thread, optionally held until `gate` is set."""
    def fake_delegate(target, task, d):
        if gate is not None:
            gate.wait(5)
        return output
    monkeypatch.setattr("agent.subagents.delegate", fake_delegate)


def test_a_result_wakes_a_new_turn_when_none_is_running(monkeypatch):
    run_now(monkeypatch)
    woke = []
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: False)
    monkeypatch.setattr("agent.background_jobs_poller._dispatch_wake",
                        lambda c, t, user, banner, prompt, owner_id="": woke.append((c, t, user, owner_id, prompt)))
    bg._run("abc", "research", "find the docs", deps(), "U1")
    assert len(woke) == 1
    channel, thread, user, owner, prompt = woke[0]
    assert (channel, thread, user, owner) == ("C1", "1.1", "AUTOMATED", "U1")
    assert "found it" in prompt and "find the docs" in prompt


def test_a_result_is_folded_into_a_running_turn(monkeypatch):
    run_now(monkeypatch)
    queued = []
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: True)
    monkeypatch.setattr("agent.steering_store.queue_steering_message",
                        lambda c, t, text, user_id, message_ts, owner_id="": queued.append((c, t, text, user_id, owner_id)))
    bg._run("abc", "general", "build it", deps(), "U1")
    assert queued and queued[0][3] == "" and "found it" in queued[0][2]
    assert queued[0][4] == "U1"


def test_a_banned_owner_gets_nothing(monkeypatch):
    run_now(monkeypatch)
    calls = []
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: calls.append(1) or False)
    bg._run("abc", "general", "x", deps("UBANNED"), "UBANNED")
    assert calls == []


def test_at_most_a_few_run_per_thread_and_each_is_forgotten_when_done(monkeypatch):
    gate = threading.Event()
    run_now(monkeypatch, gate=gate)
    delivered = threading.Semaphore(0)
    monkeypatch.setattr(bg, "_deliver", lambda *a: delivered.release())
    for _ in range(bg.MAX_PER_THREAD):
        assert bg.start("research", "look", deps()).startswith("Started")
    assert bg.start("research", "look", deps()).startswith("Error")
    assert bg.start("research", "look", deps(thread="2.2")).startswith("Started")  # another thread
    assert len(bg.running_in("C1", "1.1")) == bg.MAX_PER_THREAD
    gate.set()
    for _ in range(bg.MAX_PER_THREAD + 1):
        assert delivered.acquire(timeout=5)
    assert bg.running_in("C1", "1.1") == []


def test_bad_arguments_are_refused():
    assert bg.start("wizard", "x", deps()).startswith("Error: unknown subagent")
    assert bg.start("general", "  ", deps()).startswith("Error")


def test_subagents_cannot_start_background_subagents():
    from agent.subagents import SUBAGENT_EXCLUDED_TOOLS

    assert "start_background_subagent" in SUBAGENT_EXCLUDED_TOOLS
