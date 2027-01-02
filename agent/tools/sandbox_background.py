"""Commands in the E2B sandbox as jobs: every run_linux_command call, and every
run_background_command_tool call, runs as one.

A job is a detached process group (setsid) with its own folder, JOBS_DIR/<id>/:

    command    the command, as given
    stdout     its standard output (with pty=True: everything, as a terminal shows it)
    stderr     its standard error
    stdin      its standard input: append to it (`printf 'y\\n' >> stdin`, or
               background_command_input_tool) and the program reads it; `tail -f`
               feeds it in, so appending never blocks, and killing that feeder
               (stdin.pid) ends the input
    pid        the process group leader: `kill -- -<pid>` stops all of it
    exit_code  written when the command ends (absent if it was killed)

run_linux_command starts the job and waits for it, up to `wait` seconds (at most
MAX_WAIT): a command that finishes in time is reported like a plain command (stdout,
stderr, exit code) and its folder removed. One still running then is left running in
the background, and the result gives its id, PID and file paths instead. So is one
that's plainly waiting for input (a prompt: some process in it blocked reading stdin
after a few seconds without output), so coolton can answer it instead of waiting out
the clock. Nothing is ever killed for taking long; `!stop` kills the job it's waiting on.

Waiting happens in WAIT_CHUNK-second sandbox calls, so a stop request is noticed
between them. Each call does all its work in one script (start or keep waiting, then
print status, exit code and output between random marker lines), so a quick command
costs one round trip.

agent.background_jobs_store tracks the backgrounded jobs so agent.background_jobs_poller
can say when one finishes, and so the sandbox stays warm instead of pausing (a paused
sandbox freezes every process in it) while any job on a thread is still running: see
_rearm_or_pause and run_linux_command's own finally block.
"""

from __future__ import annotations

import base64
import re
import shlex
import uuid

from agent.sandbox_helpers import (
    SandboxGone, _proxy_env, get_live_sandbox, get_or_create_sandbox, pause_if_idle, run_command,
)

JOBS_DIR = "/home/user/.coolton/jobs"
_JOB_ID_RE = re.compile(r"^[a-f0-9]{8}$")
_DEFAULT_TAIL_LINES = 200

MAX_WAIT = 300          # run_linux_command backgrounds whatever is still running by then
WAIT_CHUNK = 20         # seconds per waiting call, between stop checks
QUIET_TICKS = 6         # half-second checks without output before "waiting for input" counts
OUTPUT_LIMIT = 100_000  # characters of each stream returned for a finished command
PREVIEW_LINES = 40      # lines of each stream shown when a command is backgrounded
MAX_TAIL_LINES = 2000   # most lines of each stream a status check returns

# How long the sandbox stays warm after each "still running" check before it
# would auto-pause with nothing re-arming it — comfortably longer than the
# poller's own interval (agent.background_jobs_poller) so normal poll cycles
# always land well inside the window and keep extending it.
BG_JOB_KEEPALIVE_SECONDS = 300

# The job itself, run detached as `bash -c WRAPPER job <dir> <cwd> <pty>`: feed stdin
# from the stdin file, run the command, record its exit code, stop the feeder.
_WRAPPER = r'''
d="$1"; cwd="$2"; pty="$3"
cd "$cwd" 2>/dev/null || cd ~
exec 3< <(exec tail -n +1 -f "$d/stdin" 2>/dev/null)
echo $! > "$d/stdin.pid"
if [ "$pty" = 1 ]; then
  script -qfec "$(cat "$d/command")" /dev/null <&3 >"$d/stdout" 2>"$d/stderr" 3<&- &
else
  bash -c "$(cat "$d/command")" <&3 >"$d/stdout" 2>"$d/stderr" 3<&- &
fi
echo $! > "$d/child.pid"
wait $!
code=$?
kill "$(cat "$d/stdin.pid")" 2>/dev/null
echo "$code" > "$d/exit_code.tmp" && mv "$d/exit_code.tmp" "$d/exit_code"
'''

# Waits on job $d for up to $limit seconds, then reports between "$m" marker lines.
# A process in the job blocked reading the job's stdin (its fd 0 is the feeder pipe)
# after QUIET_TICKS checks with no new output means it's waiting for input.
_WAITER = r'''
pid=$(cat "$d/pid" 2>/dev/null)
waiting_for_input() {
  local child in0 feeder p sc
  child=$(cat "$d/child.pid" 2>/dev/null) || return 1
  in0=$(readlink "/proc/$child/fd/0" 2>/dev/null) || return 1
  feeder=$(cat "$d/stdin.pid" 2>/dev/null)
  for p in $(pgrep -g "$pid" 2>/dev/null); do
    [ "$p" = "$feeder" ] && continue
    [ "$(readlink "/proc/$p/fd/0" 2>/dev/null)" = "$in0" ] || continue
    sc=$(cut -d' ' -f1-2 "/proc/$p/syscall" 2>/dev/null)
    if [ -n "$sc" ]; then
      # When /proc/<pid>/syscall is readable it is the answer on its own: the
      # blocked call is read/readv/preadv (0/19/295/327) with fd 0 (0x0). Do NOT
      # fall through to wchan here, because pipe_read only says "blocked on some
      # pipe", not "blocked on stdin" — pip waiting on a build subprocess's pipe
      # and git fetch waiting on its transport look exactly the same, which made a
      # silent `pip install ... | tail -2` (no output for the whole build) get
      # reported as waiting for input.
      case "$sc" in "0 0x0"|"19 0x0"|"295 0x0"|"327 0x0") return 0;; esac
      continue
    fi
    # No /proc/<pid>/syscall at all (older or hardened kernel): wchan is all we have.
    case "$(cat "/proc/$p/wchan" 2>/dev/null)" in pipe_read*|pipe_wait*) return 0;; esac
  done
  return 1
}
t0=$SECONDS; last=""; quiet=0; i=0; status=RUNNING
while :; do
  i=$((i + 1))
  if [ -f "$d/exit_code" ]; then status=DONE; break; fi
  if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
    [ -f "$d/exit_code" ] && status=DONE || status=GONE; break
  fi
  [ $((SECONDS - t0)) -ge "$limit" ] && break
  # Quick checks for the first second (most commands are done by then), then every half second.
  if [ "$i" -le 20 ]; then sleep 0.05; continue; fi
  sz="$(stat -c %s "$d/stdout" "$d/stderr" 2>/dev/null | tr '\n' ' ')"
  if [ "$sz" = "$last" ]; then quiet=$((quiet + 1)); else quiet=0; last="$sz"; fi
  if [ "$detect" = 1 ] && [ "$quiet" -ge QUIET_TICKS ] && waiting_for_input; then status=INPUT; break; fi
  sleep 0.5
done
echo "$m STATUS $status $(cat "$d/exit_code" 2>/dev/null)"
if [ "$status" = DONE ] || [ "$status" = GONE ]; then
  sizes="$(stat -c %s "$d/stdout" "$d/stderr" 2>/dev/null | tr '\n' ' ')"
  echo "$m SIZES $sizes"
  echo "$m STDOUT"; tail -c OUTPUT_LIMIT "$d/stdout" 2>/dev/null
  echo; echo "$m STDERR"; tail -c OUTPUT_LIMIT "$d/stderr" 2>/dev/null
  # A finished command that fit is reported in full, so its folder goes now (one round trip).
  if [ "$cleanup" = 1 ]; then big=0; for n in $sizes; do [ "$n" -gt OUTPUT_LIMIT ] && big=1; done
    [ "$big" = 0 ] && rm -rf "$d"; fi
else
  # Byte-capped too: a stream with no newlines is one "line" however big it is.
  echo "$m STDOUT"; tail -c OUTPUT_LIMIT "$d/stdout" 2>/dev/null | tail -n PREVIEW_LINES
  echo; echo "$m STDERR"; tail -c OUTPUT_LIMIT "$d/stderr" 2>/dev/null | tail -n PREVIEW_LINES
fi
echo; echo "$m END"
'''.replace("QUIET_TICKS", str(QUIET_TICKS)).replace("OUTPUT_LIMIT", str(OUTPUT_LIMIT)).replace(
    "PREVIEW_LINES", str(PREVIEW_LINES))


def job_dir(job_id: str) -> str:
    return f"{JOBS_DIR}/{job_id}"


def _get_sandbox(channel_id: str, thread_ts: str):
    try:
        return get_or_create_sandbox(channel_id, thread_ts)[0], None
    except Exception as e:
        return None, f"Error: {e}"


def _rearm_or_pause(sandbox, channel_id: str, thread_ts: str, still_running: bool) -> None:
    """Keep the sandbox warm if this job (or any other pending job on this
    thread) still needs it to make progress; otherwise pause as usual."""
    from agent import sandbox_keepalive
    from agent.background_jobs_store import has_pending_jobs

    if still_running or has_pending_jobs(channel_id, thread_ts):
        # Keeps it warm without cutting short a live stream's longer countdown.
        sandbox_keepalive.keep_warm(channel_id, thread_ts, BG_JOB_KEEPALIVE_SECONDS)
    else:
        pause_if_idle(channel_id, thread_ts, sandbox)



def _start_script(job_id: str, command: str, cwd: str, pty: bool) -> str:
    d = job_dir(job_id)
    # base64, not a heredoc with the command inline: this whole script is the argv of
    # the `bash -c` that runs it, so a heredoc left the command text in the harness
    # shell's own command line for as long as the job ran. `pkill -f <anything in the
    # command>` (e.g. `pkill -f mock_llm.py`) then matched that shell, killed the
    # harness mid-job, and the call failed as "couldn't start or follow the command
    # (exit -1)" with no output at all - and `pgrep -af` sprayed the entire harness
    # script into the result. The command still lands verbatim in $d/command.
    payload = base64.b64encode(command.encode()).decode()
    return "\n".join([
        f"d={shlex.quote(d)}",
        'mkdir -p "$d"',
        f"printf %s {shlex.quote(payload)} | base64 -d > \"$d/command\"",
        ': > "$d/stdin"; : > "$d/stdout"; : > "$d/stderr"',
        # On its own line: `&` with && or ; around it would background a wrapping
        # subshell, and $! would then be that subshell, not the job's group leader.
        f"setsid nohup bash -c {shlex.quote(_WRAPPER)} job \"$d\" {shlex.quote(cwd or '')} {1 if pty else 0}"
        " </dev/null >/dev/null 2>&1 &",
        'echo $! > "$d/pid"',
    ])


def _wait_script(job_id: str, limit: int, detect_input: bool, marker: str, cleanup: bool = False) -> str:
    return "\n".join([
        f"d={shlex.quote(job_dir(job_id))}",
        f"limit={int(limit)}",
        f"detect={1 if detect_input else 0}",
        f"cleanup={1 if cleanup else 0}",
        f"m={marker}",
        _WAITER,
    ])


def _parse(stdout: str, marker: str) -> dict:
    """The waiter's report: status, exit code, both streams' text, and their full sizes."""
    report = {"status": "UNKNOWN", "exit_code": None, "stdout": "", "stderr": "", "sizes": None}
    section = None
    buffers = {"STDOUT": [], "STDERR": []}
    for line in (stdout or "").split("\n"):
        if line.startswith(marker + " "):
            parts = line[len(marker) + 1:].split()
            if not parts:
                continue
            if parts[0] == "STATUS":
                report["status"] = parts[1] if len(parts) > 1 else "UNKNOWN"
                if len(parts) > 2 and parts[2].lstrip("-").isdigit():
                    report["exit_code"] = int(parts[2])
                section = None
            elif parts[0] == "SIZES":
                report["sizes"] = [int(p) for p in parts[1:] if p.isdigit()]
            elif parts[0] in buffers:
                section = parts[0]
            elif parts[0] == "END":
                section = None
            continue
        if section:
            buffers[section].append(line)
    for key, lines in buffers.items():
        text = "\n".join(lines)
        report[key.lower()] = text[:-1] if text.endswith("\n") else text
    return report


def _paths_text(job_id: str, pid: str = "") -> str:
    d = job_dir(job_id)
    lines = [f"id `{job_id}`" + (f" · PID {pid} (it's a process group: `kill -- -{pid}` stops all of it)" if pid else "")]
    lines += [f"stdout: {d}/stdout   (`tail -f` it to watch)", f"stderr: {d}/stderr",
              f"stdin:  {d}/stdin    (append input: `printf 'y\\n' >> {d}/stdin`, or background_command_input_tool)"]
    return "\n".join(lines)


def _streams_text(report: dict, label: str) -> str:
    """`label` is e.g. "Output so far": "Output so far (stdout):" and so on."""
    parts = []
    if report["stdout"].strip():
        parts.append(f"{label} (stdout):\n{report['stdout']}")
    if report["stderr"].strip():
        parts.append(f"{label} (stderr):\n{report['stderr']}")
    return "\n\n".join(parts) or f"{label}: none"


def _read_pid(sandbox, job_id: str) -> str:
    try:
        return (run_command(sandbox, f"cat {shlex.quote(job_dir(job_id))}/pid", timeout=15).stdout or "").strip()
    except Exception:
        return ""



def run_and_wait(sandbox, command: str, wait: int, envs: dict | None = None, pty: bool = False,
                 should_stop=None) -> tuple[str, str | None]:
    """Run `command` as a job and wait up to `wait` seconds (at most MAX_WAIT).

    Returns (text for the model, job_id if it's still running in the background, else None).
    `should_stop()` is asked between waits; when it says so, the job is killed."""
    wait = max(1, min(int(wait or MAX_WAIT), MAX_WAIT))
    job_id = uuid.uuid4().hex[:8]
    marker = f"COOLTON_JOB_{uuid.uuid4().hex}"
    remaining = wait
    script = _start_script(job_id, command, "", pty) + "\n" + _wait_script(job_id, min(WAIT_CHUNK, remaining), True, marker, True)
    while True:
        chunk = min(WAIT_CHUNK, remaining)
        result = run_command(sandbox, script, envs=envs, timeout=chunk + 60)
        report = _parse(result.stdout, marker)
        remaining -= chunk
        status = report["status"]
        if status in ("DONE", "GONE"):
            return _finished_text(sandbox, job_id, report), None
        if status == "UNKNOWN":
            return (f"Error: couldn't start or follow the command (exit {getattr(result, 'exit_code', '?')}): "
                    f"{(result.stderr or result.stdout or '')[-2000:]}"), None
        if status == "INPUT" or remaining <= 0:
            return _backgrounded_text(sandbox, job_id, report, wait, waiting_for_input=status == "INPUT"), job_id
        if should_stop and should_stop():
            _kill(sandbox, job_id)
            return f"Stopped: the command was killed because the run was stopped.\n\n{_streams_text(report, 'Its last output')}", None
        script = _wait_script(job_id, min(WAIT_CHUNK, remaining), True, marker, True)


def _finished_text(sandbox, job_id: str, report: dict) -> str:
    parts = []
    if report["stdout"]:
        parts.append(f"STDOUT:\n{report['stdout']}")
    if report["stderr"]:
        parts.append(f"STDERR:\n{report['stderr']}")
    if report["status"] == "GONE" and report["exit_code"] is None:
        parts.append("Exit Code: none (the process was killed)")
    else:
        parts.append(f"Exit Code: {report['exit_code']}")
    truncated = any(size > OUTPUT_LIMIT for size in (report["sizes"] or []))
    if truncated:  # kept: the waiter only removes the folder of output that fit
        parts.insert(0, f"(Output was longer than {OUTPUT_LIMIT} characters, so only its end is shown; "
                        f"the full output is in {job_dir(job_id)}/stdout and stderr.)")
    return "\n\n".join(parts)


def _backgrounded_text(sandbox, job_id: str, report: dict, wait: int, waiting_for_input: bool) -> str:
    pid = _read_pid(sandbox, job_id)
    if waiting_for_input:
        head = ("It looks like it's waiting for input (it's blocked reading stdin with no new output), "
                "so it's now running in the background. Answer it by appending to its stdin "
                "(background_command_input_tool), or kill it.")
    else:
        minutes = f"{wait // 60} min" if wait % 60 == 0 else f"{wait}s"
        head = (f"Still running after {minutes}, so it's now running in the background. "
                "You'll be told when it finishes; check on it with check_background_command_tool.")
    return f"{head}\n\n{_paths_text(job_id, pid)}\n\n{_streams_text(report, 'Output so far')}"


def _kill(sandbox, job_id: str) -> str:
    d = shlex.quote(job_dir(job_id))
    cmd = (f'if [ -f {d}/pid ]; then pid=$(cat {d}/pid); '
           f'if kill -0 "$pid" 2>/dev/null; then {{ kill -- -"$pid" || kill "$pid"; }} 2>/dev/null; echo KILLED; '
           f'else echo NOT_RUNNING; fi; '
           f'else echo UNKNOWN; fi')
    try:
        return (run_command(sandbox, cmd, timeout=15).stdout or "").strip()
    except Exception as e:
        return f"Error: {e}"



def run_background_command(channel_id: str, thread_ts: str, command: str, user_id: str, cwd: str = "",
                           pty: bool = False, turn_jobs: list | None = None) -> str:
    """Start `command` in the background and return its id, PID and file paths at once. It
    gets the same GitHub proxy environment run_linux_command's commands do.

    With `turn_jobs` (the run's deps.turn_jobs), the job ends with that run: its id goes
    in the list and end_turn_jobs kills it when the run is over."""
    try:
        sandbox, proxy_info = get_or_create_sandbox(channel_id, thread_ts)
    except Exception as e:
        return f"Error: {e}"
    envs = _proxy_env(proxy_info)
    job_id = uuid.uuid4().hex[:8]
    try:
        result = run_command(sandbox, _start_script(job_id, command, cwd, pty), envs=envs, timeout=30)
    except Exception as e:
        pause_if_idle(channel_id, thread_ts, sandbox)
        return f"Error starting background command: {e}"
    if result.exit_code != 0:
        pause_if_idle(channel_id, thread_ts, sandbox)
        return f"Error starting background command (exit {result.exit_code}): {result.stderr}"
    from agent import background_jobs_store

    ends_with_turn = turn_jobs is not None
    if ends_with_turn:
        turn_jobs.append(job_id)
        _live_turn_jobs.add(job_id)
    background_jobs_store.register_job(job_id, channel_id, thread_ts, user_id, command,
                                       ends_with_turn=ends_with_turn)
    pid = _read_pid(sandbox, job_id)
    _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=True)
    if ends_with_turn:
        return (f"Started in the background; it's killed when you finish this reply.\n\n"
                f"{_paths_text(job_id, pid)}")
    return (f"Started in the background.\n\n{_paths_text(job_id, pid)}\n\nYou'll be told when it finishes; "
            "no need to poll check_background_command_tool just to wait.")


# Ids of ends_with_turn jobs whose run is still going in this process. One the store
# still has that isn't here lost its run (the process restarted mid-turn), so the poller
# ends it (agent.background_jobs_poller).
_live_turn_jobs: set[str] = set()


def is_live_turn_job(job_id: str) -> bool:
    return job_id in _live_turn_jobs


def end_turn_jobs(deps) -> None:
    """Kill the ends_with_turn jobs a run started, at the end of that run. Never raises."""
    job_ids, deps.turn_jobs = list(getattr(deps, "turn_jobs", None) or []), []
    if not job_ids:
        return
    from agent.background_jobs_store import unregister_job
    for job_id in job_ids:
        _live_turn_jobs.discard(job_id)
        unregister_job(job_id)
    end_jobs(deps.channel_id, deps.thread_ts, job_ids)


def end_jobs(channel_id: str, thread_ts: str, job_ids: list[str]) -> None:
    """Kill these jobs in the thread's sandbox, if it still has one. Never raises."""
    import logging
    try:
        sandbox = get_live_sandbox(channel_id, thread_ts)[0]
        for job_id in job_ids:
            _kill(sandbox, job_id)
    except SandboxGone:
        pass
    except Exception:
        logging.getLogger(__name__).warning("Couldn't end jobs %s", job_ids, exc_info=True)


def _status_report(sandbox, job_id: str, tail_lines: int) -> dict:
    """{"status": RUNNING|EXITED|KILLED|UNKNOWN, "exit_code", "stdout", "stderr", "pid"} for a job."""
    d = shlex.quote(job_dir(job_id))
    marker = f"COOLTON_JOB_{uuid.uuid4().hex}"
    n = max(1, min(int(tail_lines), MAX_TAIL_LINES))
    # Each stream's tail is byte-capped as well: one with no newlines is a single "line".
    tail = f"tail -c {OUTPUT_LIMIT}"
    script = "\n".join([
        f"m={marker}; d={d}",
        'if [ -f "$d/pid" ]; then',
        '  pid=$(cat "$d/pid")',
        '  if [ -f "$d/exit_code" ]; then s=EXITED; elif kill -0 "$pid" 2>/dev/null; then s=RUNNING; else s=KILLED; fi',
        '  echo "$m STATUS $s $(cat "$d/exit_code" 2>/dev/null)"; echo "$m PID $pid"',
        f'  echo "$m STDOUT"; {tail} "$d/stdout" 2>/dev/null | tail -n {n}; echo; echo "$m STDERR"; {tail} "$d/stderr" 2>/dev/null | tail -n {n}',
        'else echo "$m STATUS UNKNOWN"; fi',
        'echo; echo "$m END"',
    ])
    result = run_command(sandbox, script, timeout=20)
    if f"{marker} STATUS" not in (result.stdout or ""):
        # Not "no such job": the script itself didn't answer (it always prints a status).
        raise RuntimeError(f"no status from the sandbox (exit {getattr(result, 'exit_code', '?')})")
    report = _parse(result.stdout, marker)
    pid_match = re.search(rf"{marker} PID (\d+)", result.stdout or "")
    report["pid"] = pid_match.group(1) if pid_match else ""
    return report


def get_job_status(channel_id: str, thread_ts: str, job_id: str, tail_lines: int = _DEFAULT_TAIL_LINES):
    """One job's status and recent output, updating the keepalive and the job registry to match.

    Returns (status, output) with status "RUNNING", "EXITED" (a killed job counts) or "LOST"
    (its sandbox was recycled or replaced, so the job is gone), or an error string (invalid
    job id, sandbox connect failure, no answer from the sandbox: try again later). It
    never makes a new sandbox: the job can't be in one."""
    from agent.background_jobs_store import unregister_job

    if not _JOB_ID_RE.match(job_id or ""):
        return f"Error: invalid job id {job_id!r}."
    try:
        sandbox = get_live_sandbox(channel_id, thread_ts)[0]
    except SandboxGone:
        unregister_job(job_id)
        return "LOST", "Its sandbox was recycled (E2B ends a sandbox after its maximum lifetime), so the job is gone."
    except Exception as e:
        return f"Error: {e}"
    try:
        report = _status_report(sandbox, job_id, tail_lines)
    except Exception as e:
        _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
        return f"Error checking background command: {e}"
    if report["status"] == "UNKNOWN":  # no folder for it: the sandbox was replaced since it started
        unregister_job(job_id)
        _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
        return "LOST", "Its sandbox was replaced since it started, so the job is gone."
    status = "EXITED" if report["status"] == "KILLED" else report["status"]
    if status != "RUNNING":
        unregister_job(job_id)
    _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=(status == "RUNNING"))
    output = _streams_text(report, "Last output")
    if report["status"] == "EXITED" and report["exit_code"] is not None:
        output = f"Exit code {report['exit_code']}.\n\n{output}"
    elif report["status"] == "KILLED":
        output = f"It was killed (no exit code).\n\n{output}"
    return status, output


def check_background_command(channel_id: str, thread_ts: str, job_id: str, tail_lines: int = _DEFAULT_TAIL_LINES) -> str:
    """Whether a job is still running, its PID and paths, and the end of its output."""
    if not _JOB_ID_RE.match(job_id or ""):
        return f"Error: invalid job id {job_id!r}."
    sandbox, err = _get_sandbox(channel_id, thread_ts)
    if err:
        return err
    try:
        report = _status_report(sandbox, job_id, tail_lines)
    except Exception as e:
        _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
        return f"Error checking background command: {e}"
    status = report["status"]
    if status != "RUNNING":
        from agent.background_jobs_store import unregister_job
        unregister_job(job_id)
    _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=(status == "RUNNING"))
    if status == "UNKNOWN":
        return f"Error: no background command with id `{job_id}` found (or its sandbox was recreated since it started)."
    label = {"RUNNING": "is still running", "KILLED": "was killed",
             "EXITED": f"finished (exit code {report['exit_code']})" if report["exit_code"] is not None else "finished"}[status]
    return f"Job `{job_id}` {label}.\n\n{_paths_text(job_id, report['pid'])}\n\n{_streams_text(report, f'Last {tail_lines} lines')}"


def kill_background_command(channel_id: str, thread_ts: str, job_id: str) -> str:
    """Kill a job's whole process group."""
    if not _JOB_ID_RE.match(job_id or ""):
        return f"Error: invalid job id {job_id!r}."
    sandbox, err = _get_sandbox(channel_id, thread_ts)
    if err:
        return err
    status = _kill(sandbox, job_id)
    from agent.background_jobs_store import unregister_job
    unregister_job(job_id)
    _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
    if status.startswith("Error"):
        return f"Error killing background command: {status[7:]}"
    if status == "UNKNOWN":
        return f"Error: no background command with id `{job_id}` found."
    if status == "KILLED":
        return f"Killed job `{job_id}`."
    return f"Job `{job_id}` was not running (already finished)."


def send_input(channel_id: str, thread_ts: str, job_id: str, text: str, newline: bool = True,
               close: bool = False, wait_seconds: int = 3) -> str:
    """Append `text` to a job's stdin (and/or end its input), wait briefly, show what it printed."""
    if not _JOB_ID_RE.match(job_id or ""):
        return f"Error: invalid job id {job_id!r}."
    sandbox, err = _get_sandbox(channel_id, thread_ts)
    if err:
        return err
    d = shlex.quote(job_dir(job_id))
    # Text plus Enter by default; Enter alone with no text; nothing extra when only ending input.
    data = (text or "") + ("\n" if newline and (text or not close) else "")
    lines = [f'[ -f {d}/pid ] || {{ echo NOJOB; exit 0; }}']
    if data:
        encoded = base64.b64encode(data.encode()).decode()
        lines.append(f"printf %s {encoded} | base64 -d >> {d}/stdin")
    if close:
        lines.append(f'kill "$(cat {d}/stdin.pid)" 2>/dev/null')
    try:
        result = run_command(sandbox, "\n".join(lines), timeout=20)
        if "NOJOB" in (result.stdout or ""):
            _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
            return f"Error: no background command with id `{job_id}` found."
        marker = f"COOLTON_JOB_{uuid.uuid4().hex}"
        waited = run_command(sandbox, _wait_script(job_id, max(1, min(int(wait_seconds), 30)), False, marker),
                             timeout=int(wait_seconds) + 60)
        report = _parse(waited.stdout, marker)
    except Exception as e:
        _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=False)
        return f"Error sending input: {e}"
    running = report["status"] not in ("DONE", "GONE")
    _rearm_or_pause(sandbox, channel_id, thread_ts, still_running=running)
    sent = ("Sent the input" + (" and ended its input" if close else "")) if data else "Ended its input"
    state = "It's still running." if running else (
        f"It finished (exit code {report['exit_code']})." if report["exit_code"] is not None else "It ended.")
    label = "Output so far" if running else "Its last output"
    return f"{sent}. {state}\n\n{_streams_text(report, label)}"
