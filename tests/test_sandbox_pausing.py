"""Nothing pauses a thread's sandbox while it's in use: a tool still working in it, a
person controlling its desktop, or a live stream's keepalive countdown. Pausing freezes
every process in it, so opencode died and streams went dark when a background job
finished (or a parallel command ended) at the wrong moment."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import sandbox_helpers, sandbox_keepalive
from agent.tools import data_analysis, human_control, sandbox_background as sb

C, T = "C-pause", "1.5"


@pytest.fixture
def env(monkeypatch):
    sandbox = SimpleNamespace(sandbox_id="sbx1", pause=Mock())
    monkeypatch.setattr(sb, "get_or_create_sandbox", lambda c, t: (sandbox, None))
    monkeypatch.setattr(sb, "get_live_sandbox", lambda c, t: (sandbox, None))
    monkeypatch.setattr(data_analysis, "get_or_create_sandbox", lambda c, t: (sandbox, None))
    monkeypatch.setattr(sb, "_status_report", lambda s, j, n: {
        "status": "EXITED", "exit_code": 0, "stdout": "done", "stderr": "", "sizes": None, "pid": "1"})
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda c, t: False)
    monkeypatch.setattr("agent.background_jobs_store.unregister_job", lambda j: None)
    monkeypatch.setattr(sandbox_helpers, "connect_sandbox", lambda sid: sandbox)
    monkeypatch.setattr(sandbox_helpers, "get_thread_sandbox_id", lambda c, t: "sbx1")
    return sandbox


def test_a_job_finishing_doesnt_pause_the_sandbox_mid_opencode(env, monkeypatch):
    paused_during = []

    def fake_run_command(sbx, cmd, timeout=60, **kw):
        if "opencode run" in cmd:
            sb.get_job_status(C, T, "abc123de")  # the poller, meanwhile
            paused_during.append(env.pause.called)
            return SimpleNamespace(stdout="ok", stderr="")
        return SimpleNamespace(stdout="/usr/bin/opencode", stderr="")

    monkeypatch.setattr(data_analysis, "run_command", fake_run_command)
    data_analysis.run_opencode_in_sandbox(C, T, "fix the bug")

    assert paused_during == [False]


def test_a_job_finishing_doesnt_pause_it_while_a_person_has_control(env, monkeypatch):
    monkeypatch.setattr(human_control, "active", lambda c, t: True)
    sb.get_job_status(C, T, "abc123de")
    assert not env.pause.called


def test_a_job_finishing_still_pauses_an_idle_sandbox(env):
    sb.get_job_status(C, T, "abc123de")
    assert env.pause.called


def test_another_command_ending_doesnt_pause_it_during_a_live_stream(env):
    sandbox_keepalive.arm(C, T, 120)  # computer_stream_tool
    with sandbox_helpers.sandbox_use(C, T) as use:  # someone else's run_linux_command
        use.sandbox = env
    assert not env.pause.called

    sandbox_keepalive.cancel(C, T)  # the end of the turn
    assert sandbox_helpers.pause_if_idle(C, T)
    assert env.pause.called


def test_a_running_job_doesnt_cut_a_longer_stream_countdown_short(env, monkeypatch):
    sandbox_keepalive.arm(C, T, 900)  # set_sandbox_keepalive_tool
    monkeypatch.setattr(sb, "_status_report", lambda s, j, n: {
        "status": "RUNNING", "exit_code": None, "stdout": "", "stderr": "", "sizes": None, "pid": "1"})

    sb.get_job_status(C, T, "abc123de")

    assert sandbox_keepalive._timers[(C, T)].interval > sb.BG_JOB_KEEPALIVE_SECONDS
    assert sandbox_keepalive.holding(C, T)
