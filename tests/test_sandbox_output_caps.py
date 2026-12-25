"""Output pulled back from the sandbox is capped inside the sandbox: E2B buffers all of a
command's output in coolton's own process, so a job printing gigabytes without newlines
(`cat /dev/zero`) must never come back whole. These run the real shell scripts locally."""

import subprocess
import sys
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import agent.agent  # noqa: F401
from agent import sandbox_helpers
from agent.tools import sandbox_background as sb

agent_mod = sys.modules["agent.agent"]
BIG = 8 * 1024 * 1024  # 8 MB with no newline


class LocalSandbox:
    """Runs commands with local bash, with /home/user mapped to a temp folder."""

    def __init__(self, home):
        self.home = str(home)
        self.sandbox_id = f"sbx-{uuid.uuid4().hex}"
        sandbox = self

        class _Commands:
            def run(self, script, timeout=None, envs=None, **k):
                p = subprocess.run(["bash", "-c", script.replace("/home/user", sandbox.home)],
                                   capture_output=True, text=True, timeout=60)
                return SimpleNamespace(stdout=p.stdout, stderr=p.stderr, exit_code=p.returncode)

        class _Files:
            def write(self, path, content):
                with open(path.replace("/home/user", sandbox.home), "w") as f:
                    f.write(content)

        self.commands, self.files = _Commands(), _Files()


def _running_job(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "JOBS_DIR", str(tmp_path))
    d = tmp_path / "abcd1234"
    d.mkdir()
    sleeper = subprocess.Popen(["sleep", "30"])
    (d / "pid").write_text(str(sleeper.pid))
    (d / "stdout").write_bytes(b"x" * BIG)
    (d / "stderr").write_bytes(b"")
    return d, sleeper


def test_a_status_poll_of_a_job_without_newlines_is_byte_capped(tmp_path, monkeypatch):
    _, sleeper = _running_job(tmp_path, monkeypatch)
    try:
        report = sb._status_report(LocalSandbox(tmp_path), "abcd1234", 100)
    finally:
        sleeper.kill()
    assert report["status"] == "RUNNING"
    assert 0 < len(report["stdout"]) <= sb.OUTPUT_LIMIT


def test_the_preview_of_a_backgrounded_job_is_byte_capped(tmp_path, monkeypatch):
    _, sleeper = _running_job(tmp_path, monkeypatch)
    marker = f"M{uuid.uuid4().hex}"
    try:
        result = LocalSandbox(tmp_path).commands.run(sb._wait_script("abcd1234", 1, False, marker))
    finally:
        sleeper.kill()
    report = sb._parse(result.stdout, marker)
    assert report["status"] == "RUNNING"
    assert 0 < len(report["stdout"]) <= sb.OUTPUT_LIMIT


def test_code_mode_output_is_capped_in_the_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod, "start_tool_proxy", lambda: None)
    monkeypatch.setattr(agent_mod, "issue_sandbox_token", lambda sid: "run-token", raising=False)
    monkeypatch.setattr(agent_mod, "revoke_sandbox_token", lambda tok: None, raising=False)

    @contextmanager
    def fake_use(*a):
        yield MagicMock()

    monkeypatch.setattr(agent_mod, "sandbox_use", fake_use)
    sandbox = LocalSandbox(tmp_path)
    monkeypatch.setattr(agent_mod, "get_or_create_sandbox",
                        lambda c, t: (sandbox, {"token": "gh", "proxy_host": "h"}))
    ctx = MagicMock()
    ctx.deps.channel_id, ctx.deps.thread_ts, ctx.deps.excluded_tools = "C1", "1.0", None

    out = agent_mod.code_mode(ctx, f"import sys\nsys.stdout.write('y' * {BIG})\nsys.exit(4)")

    assert len(out) < 2 * sandbox_helpers.CAPPED_OUTPUT_BYTES
    assert "output cut to its last" in out
    assert "Exit Code: 4" in out
