"""agent/tools/sandbox_background.py: commands as jobs in the sandbox, each with its own
folder (stdout, stderr, stdin, pid, exit_code) under JOBS_DIR.

The shell itself was checked against a real E2B sandbox (prompts handed back early,
input through the stdin file, end of input, pty, killing the whole group). These tests
fake sandbox.commands.run: they check the scripts built and how the waiter's report
(between random marker lines) is read. Job tracking (agent.background_jobs_store) and
the keepalive are faked so nothing touches background_jobs.json or starts a timer.
"""

import contextlib
import os
import re
import shutil
import signal
import subprocess
from types import SimpleNamespace

import pytest

from agent.tools import sandbox_background as bg


def report(script, status="DONE", code: int | None = 0, out="", err="", sizes=None, pid=None):
    m = re.search(r"(COOLTON_JOB_[0-9a-f]+)", script).group(1)
    lines = [f"{m} STATUS {status} {'' if code is None else code}"]
    if pid:
        lines.append(f"{m} PID {pid}")
    if sizes is not None:
        lines.append(f"{m} SIZES {' '.join(map(str, sizes))}")
    lines += [f"{m} STDOUT", out, "", f"{m} STDERR", err, "", f"{m} END"]
    return SimpleNamespace(stdout="\n".join(lines) + "\n", stderr="", exit_code=0)


class FakeSandbox:
    """Answers each script with `respond(script)` (or a plain ok)."""

    def __init__(self, respond=None):
        self.scripts = []
        self.respond = respond
        self.paused = 0
        self.commands = self

    def run(self, cmd, envs=None, timeout=None):
        self.scripts.append(cmd)
        if self.respond:
            answer = self.respond(cmd)
            if answer is not None:
                return answer
        return SimpleNamespace(stdout="4242" if cmd.startswith("cat ") else "", stderr="", exit_code=0)

    def pause(self):
        self.paused += 1


@pytest.fixture
def sandbox_env(monkeypatch):
    def _patch(respond=None):
        fake = FakeSandbox(respond)
        monkeypatch.setattr(bg, "get_or_create_sandbox", lambda c, t: (fake, {}))
        monkeypatch.setattr(bg, "get_live_sandbox", lambda c, t: (fake, {}))
        return fake

    return _patch


@pytest.fixture(autouse=True)
def bg_store(monkeypatch):
    from agent import background_jobs_store, sandbox_keepalive

    state = SimpleNamespace(registered=[], unregistered=[], armed=[], ends_with_turn=[],
                            has_pending=lambda c, t: False)

    def register(*a, started_at=None, ends_with_turn=False):
        state.registered.append(a)
        if ends_with_turn:
            state.ends_with_turn.append(a[0])

    monkeypatch.setattr(background_jobs_store, "register_job", register)
    monkeypatch.setattr(background_jobs_store, "unregister_job", lambda job_id: state.unregistered.append(job_id))
    monkeypatch.setattr(background_jobs_store, "has_pending_jobs", lambda c, t: state.has_pending(c, t))
    monkeypatch.setattr(sandbox_keepalive, "arm", lambda c, t, s: state.armed.append((c, t, s)))
    monkeypatch.setattr(sandbox_keepalive, "keep_warm", lambda c, t, s: state.armed.append((c, t, s)))
    return state


def job_id_in(text):
    return re.search(r"id `([0-9a-f]{8})`", text).group(1)


# run_and_wait (run_linux_command)

def test_a_quick_command_is_reported_like_a_plain_one_in_one_round_trip():
    sb = FakeSandbox(lambda s: report(s, code=0, out="hello", err="warn", sizes=[5, 4]) if "STATUS" in s else None)
    text, job = bg.run_and_wait(sb, "echo hello", 300)
    assert job is None
    assert text == "STDOUT:\nhello\n\nSTDERR:\nwarn\n\nExit Code: 0"
    assert len(sb.scripts) == 1
    assert "cleanup=1" in sb.scripts[0]  # the waiter removes the folder of output it reported in full


def test_the_command_is_written_verbatim_and_started_detached_in_its_own_group():
    sb = FakeSandbox(lambda s: report(s, sizes=[0, 0]) if "STATUS" in s else None)
    command = "cd /tmp\necho \"$HOME\" 'quoted' `date`"
    bg.run_and_wait(sb, command, 10)
    script = sb.scripts[0]
    import base64
    encoded = re.search(r'printf %s (\S+) \| base64 -d > "\$d/command"', script)
    assert encoded and base64.b64decode(encoded.group(1)).decode() == command
    # The command text must not appear in the script itself: this script is the argv of
    # the harness's own `bash -c`, so a `pkill -f <something in the command>` would match
    # the harness and kill it mid-job (the call then failed with "couldn't start or
    # follow the command (exit -1)" and no output).
    assert command not in script
    # Backgrounded on its own (no && or ; around the &), so $! is the setsid'd group leader.
    assert re.search(r'^setsid nohup bash -c .* job "\$d" \S+ [01] </dev/null >/dev/null 2>&1 &\necho \$! > "\$d/pid"$',
                     script, re.S | re.M)


def test_output_too_long_to_return_keeps_its_folder_and_says_where():
    big = bg.OUTPUT_LIMIT + 1
    sb = FakeSandbox(lambda s: report(s, out="tail end", sizes=[big, 0]) if "STATUS" in s else None)
    text, _ = bg.run_and_wait(sb, "cat huge", 10)
    assert "only its end is shown" in text and "/home/user/.coolton/jobs/" in text


def test_a_killed_command_says_so():
    sb = FakeSandbox(lambda s: report(s, status="GONE", code=None, sizes=[0, 0]) if "STATUS" in s else None)
    text, job = bg.run_and_wait(sb, "sleep 5", 10)
    assert job is None and "the process was killed" in text


def test_waiting_continues_in_chunks_until_the_limit_then_backgrounds():
    sb = FakeSandbox(lambda s: report(s, status="RUNNING", out="building") if "STATUS" in s else None)
    text, job = bg.run_and_wait(sb, "make", 50)
    waits = [s for s in sb.scripts if "limit=" in s]
    assert [int(re.search(r"limit=(\d+)", s).group(1)) for s in waits] == [20, 20, 10]
    assert sum("setsid" in s for s in waits) == 1  # started once, then only waited on
    assert job and f"/home/user/.coolton/jobs/{job}/stdin" in text
    assert "Still running after 50s" in text and "PID 4242" in text and "building" in text


def test_a_prompt_is_handed_back_early():
    sb = FakeSandbox(lambda s: report(s, status="INPUT", out="Continue? [y/N]") if "STATUS" in s else None)
    text, job = bg.run_and_wait(sb, "apt-get install x", 300)
    assert job and "waiting for input" in text and "Continue? [y/N]" in text
    assert len([s for s in sb.scripts if "limit=" in s]) == 1


def test_a_stop_kills_the_job():
    sb = FakeSandbox(lambda s: report(s, status="RUNNING") if "STATUS" in s else None)
    text, job = bg.run_and_wait(sb, "sleep 1000", 300, should_stop=lambda: True)
    assert job is None and text.startswith("Stopped")
    assert any("kill -- -" in s for s in sb.scripts)


def test_the_wait_is_capped_at_five_minutes():
    sb = FakeSandbox(lambda s: report(s, status="RUNNING") if "STATUS" in s else None)
    text, _ = bg.run_and_wait(sb, "sleep 1000", 99999)
    assert "Still running after 5 min" in text


def test_pty_runs_it_under_script():
    sb = FakeSandbox(lambda s: report(s, sizes=[0, 0]) if "STATUS" in s else None)
    bg.run_and_wait(sb, "ssh host", 10, pty=True)
    assert re.search(r'job "\$d" \'\' 1 </dev/null', sb.scripts[0])
    assert "script -qfec" in sb.scripts[0]


# run_background_command

def test_run_background_command_returns_id_pid_and_paths(sandbox_env, bg_store):
    sb = sandbox_env()
    text = bg.run_background_command("C1", "1.2", "npm run dev", "U1", cwd="/home/user/app")
    job = job_id_in(text)
    assert "PID 4242" in text and f"{bg.JOBS_DIR}/{job}/stdout" in text and f"{bg.JOBS_DIR}/{job}/stdin" in text
    assert "/home/user/app" in sb.scripts[0]
    assert bg_store.registered == [(job, "C1", "1.2", "U1", "npm run dev")]
    assert bg_store.armed and sb.paused == 0


def test_a_job_that_ends_with_the_turn_is_killed_when_the_run_ends(sandbox_env, bg_store):
    sb = sandbox_env()
    deps = SimpleNamespace(channel_id="C1", thread_ts="1.2", turn_jobs=[])
    text = bg.run_background_command("C1", "1.2", "Xvfb :99", "U1", turn_jobs=deps.turn_jobs)
    job = job_id_in(text)
    assert deps.turn_jobs == [job] and bg_store.ends_with_turn == [job] and bg.is_live_turn_job(job)
    assert "killed when you finish this reply" in text

    sb.scripts.clear()
    bg.end_turn_jobs(deps)
    assert bg_store.unregistered == [job] and deps.turn_jobs == [] and not bg.is_live_turn_job(job)
    assert len(sb.scripts) == 1 and f"{bg.JOBS_DIR}/{job}/pid" in sb.scripts[0] and "kill -- -" in sb.scripts[0]


def test_a_plain_background_job_is_left_running_when_the_run_ends(sandbox_env, bg_store):
    sb = sandbox_env()
    deps = SimpleNamespace(channel_id="C1", thread_ts="1.2", turn_jobs=[])
    bg.run_background_command("C1", "1.2", "npm run dev", "U1")
    sb.scripts.clear()
    bg.end_turn_jobs(deps)
    assert bg_store.ends_with_turn == [] and bg_store.unregistered == [] and sb.scripts == []


def test_ending_turn_jobs_whose_sandbox_is_gone_does_not_raise(monkeypatch, bg_store):
    def gone(c, t):
        raise bg.SandboxGone("recycled")

    monkeypatch.setattr(bg, "get_live_sandbox", gone)
    deps = SimpleNamespace(channel_id="C1", thread_ts="1.2", turn_jobs=["abcd1234"])
    bg.end_turn_jobs(deps)
    assert bg_store.unregistered == ["abcd1234"]


def test_run_background_command_doesnt_register_a_failed_start(sandbox_env, bg_store):
    sb = sandbox_env(lambda s: SimpleNamespace(stdout="", stderr="no space", exit_code=1) if "setsid" in s else None)
    text = bg.run_background_command("C1", "1.2", "x", "U1")
    assert "no space" in text and bg_store.registered == [] and sb.paused == 1


def test_run_background_command_propagates_sandbox_errors(monkeypatch):
    def boom(c, t):
        raise RuntimeError("E2B down")

    monkeypatch.setattr(bg, "get_or_create_sandbox", boom)
    assert bg.run_background_command("C1", "1.2", "x", "U1") == "Error: E2B down"


# status, check, kill, input

def test_status_running_keeps_the_sandbox_warm(sandbox_env, bg_store):
    sandbox_env(lambda s: report(s, status="RUNNING", code=None, out="tick", pid="77") if "STATUS" in s else None)
    status, output = bg.get_job_status("C1", "1.2", "abcd1234")
    assert status == "RUNNING" and "tick" in output
    assert bg_store.unregistered == [] and bg_store.armed


def test_status_finished_unregisters_with_its_exit_code(sandbox_env, bg_store):
    sandbox_env(lambda s: report(s, status="EXITED", code=3, out="done") if "STATUS" in s else None)
    status, output = bg.get_job_status("C1", "1.2", "abcd1234")
    assert status == "EXITED" and output.startswith("Exit code 3.") and bg_store.unregistered == ["abcd1234"]


def test_a_killed_job_counts_as_ended(sandbox_env, bg_store):
    sandbox_env(lambda s: report(s, status="KILLED", code=None) if "STATUS" in s else None)
    status, output = bg.get_job_status("C1", "1.2", "abcd1234")
    assert status == "EXITED" and "killed" in output


def test_check_shows_pid_paths_and_both_streams(sandbox_env):
    sandbox_env(lambda s: report(s, status="RUNNING", code=None, out="o", err="e", pid="77") if "STATUS" in s else None)
    text = bg.check_background_command("C1", "1.2", "abcd1234", tail_lines=5)
    assert "is still running" in text and "PID 77" in text and "kill -- -77" in text
    assert "Last 5 lines (stdout):\no" in text and "Last 5 lines (stderr):\ne" in text


def test_check_unknown_and_malformed_ids(sandbox_env):
    sandbox_env(lambda s: report(s, status="UNKNOWN", code=None) if "STATUS" in s else None)
    assert "no background command" in bg.check_background_command("C1", "1.2", "abcd1234")
    assert bg.check_background_command("C1", "1.2", "../etc").startswith("Error: invalid job id")


def test_kill_stops_the_whole_group(sandbox_env, bg_store):
    sb = sandbox_env(lambda s: SimpleNamespace(stdout="KILLED\n", stderr="", exit_code=0) if "kill" in s else None)
    assert bg.kill_background_command("C1", "1.2", "abcd1234") == "Killed job `abcd1234`."
    assert 'kill -- -"$pid"' in sb.scripts[0] and bg_store.unregistered == ["abcd1234"]


def test_input_is_appended_without_shell_quoting_issues(sandbox_env):
    sb = sandbox_env(lambda s: report(s, status="RUNNING", code=None, out="got it") if "STATUS" in s else None)
    text = bg.send_input("C1", "1.2", "abcd1234", "it's $HOME `x`")
    import base64
    sent = re.search(r"printf %s (\S+) \| base64 -d >> ", sb.scripts[0]).group(1)
    assert base64.b64decode(sent).decode() == "it's $HOME `x`\n"
    assert text.startswith("Sent the input. It's still running.") and "got it" in text


def test_input_can_end_stdin(sandbox_env):
    sb = sandbox_env(lambda s: report(s, status="DONE", code=0, out="a\nb", sizes=[3, 0]) if "STATUS" in s else None)
    text = bg.send_input("C1", "1.2", "abcd1234", "", newline=False, close=True)
    assert "base64" not in sb.scripts[0] and "stdin.pid" in sb.scripts[0]
    assert text.startswith("Ended its input. It finished (exit code 0).")


def test_enter_alone_sends_a_newline(sandbox_env):
    import base64
    sb = sandbox_env(lambda s: report(s, status="RUNNING", code=None) if "STATUS" in s else None)
    bg.send_input("C1", "1.2", "abcd1234", "")
    sent = re.search(r"printf %s (\S+) \| base64", sb.scripts[0]).group(1)
    assert base64.b64decode(sent) == b"\n"


def test_input_to_a_missing_job(sandbox_env):
    sandbox_env(lambda s: SimpleNamespace(stdout="NOJOB\n", stderr="", exit_code=0) if "NOJOB" in s else None)
    assert "no background command" in bg.send_input("C1", "1.2", "abcd1234", "y")


# the real shell, on Linux: what counts as waiting for input

# Keeps the job's stdin as fd 0 while blocked reading another pipe, as pip does during a
# source build and git during a quiet clone.
_READS_ANOTHER_PIPE = "exec python3 -c 'import os; r, w = os.pipe(); os.read(r, 1)' 2>&1"


@pytest.mark.skipif(not os.path.exists("/proc/self/syscall") or not shutil.which("setsid"),
                    reason="needs Linux's /proc and setsid")
@pytest.mark.parametrize("command, waiting", [
    (_READS_ANOTHER_PIPE, False),
    ("sleep 30", False),
    ("read -p 'Continue? [y/N] ' x", True),
    ("python3 -c 'input(\"Name: \")'", True),
])
def test_only_a_command_reading_its_own_stdin_is_waiting_for_input(tmp_path, monkeypatch, command, waiting):
    monkeypatch.setattr(bg, "JOBS_DIR", str(tmp_path))

    class LocalShell:
        def run(self, cmd, envs=None, timeout=None):
            done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=60)
            return SimpleNamespace(stdout=done.stdout, stderr=done.stderr, exit_code=done.returncode)

    sandbox = SimpleNamespace(commands=LocalShell())
    try:
        text, job = bg.run_and_wait(sandbox, command, 6)
        assert job and ("waiting for input" in text) is waiting, text
    finally:
        for pid_file in tmp_path.glob("*/pid"):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(int(pid_file.read_text()), signal.SIGKILL)

