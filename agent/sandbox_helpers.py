# agent/sandbox_helpers.py
"""Sandbox lifecycle helpers shared across all coolton tools.

Centralizes E2B sandbox creation / connection / reuse so every tool behaves the
same way:

- If the thread has no sandbox yet, one is created and provisioned on demand, so
  tools never have to tell the user to "run a command first".
- E2B recycles sandboxes (idle timeout / max lifetime), leaving stale ids in the
  store. connect() to a dead id does not fail eagerly, so a probe ("echo active")
  surfaces the lifecycle error at a predictable point; the stale id is then dropped
  and a fresh provisioned sandbox takes its place.
- Several tool calls can use one thread's sandbox at once (parallel tool calls,
  parallel subagents). Creating it is serialized per thread, so they never make two,
  and a call that's done only pauses it when no other call is still using it
  (sandbox_use / pause_if_idle); otherwise the last one to finish does.
- A sandbox runs for at most SANDBOX_TIMEOUT_SECONDS after it's last connected to,
  then E2B PAUSES it (lifecycle on_timeout "pause"), so nothing in it is lost. E2B's
  own default is 300 seconds and then KILL, which deleted the files of any tool that
  didn't pause the sandbox itself, background jobs, and long commands.
- Its GitHub proxy token is replaced with a fresh one once it's
  TOKEN_REFRESH_AFTER_SECONDS old; the proxy expires tokens on its own.
"""

import functools
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

from e2b import Sandbox
from e2b.exceptions import SandboxNotFoundException

from agent.github_proxy_client import (
    PUBLIC_PROXY_HOST,
    TOKEN_REFRESH_AFTER_SECONDS,
    issue_sandbox_token,
    revoke_sandbox_token,
)
from agent.keyed_locks import KeyedLocks
from agent.sandbox_store import (
    delete_thread_sandbox_id,
    get_thread_sandbox_id,
    save_thread_sandbox_id,
)

logger = logging.getLogger(__name__)

# Every sandbox's GitHub proxy tokens issued in the last day (the proxy honours them that
# long), saved: after a restart they can still be revoked with their sandbox and are still
# redacted. sandbox id -> list of {"token", "issued_at"}, newest last.
PROXY_TOKENS_FILE = "sandbox_proxy_tokens.json"
_proxy_tokens_lock = threading.Lock()
_proxy_tokens_redacted = False
_PROXY_TOKEN_TTL_SECONDS = 24 * 3600


def _load_proxy_tokens() -> dict:
    """The live tokens (caller holds _proxy_tokens_lock), registered for redaction once."""
    global _proxy_tokens_redacted
    from agent.json_file import load_json

    now = time.time()
    data = {
        sid: live for sid, tokens in load_json(PROXY_TOKENS_FILE).items()
        if isinstance(tokens, list)
        and (live := [t for t in tokens if now - t.get("issued_at", 0) < _PROXY_TOKEN_TTL_SECONDS])
    }
    if not _proxy_tokens_redacted:
        from agent.redact import add_runtime_secret

        for tokens in data.values():
            for t in tokens:
                add_runtime_secret("SANDBOX_PROXY_TOKEN", t.get("token", ""))
        _proxy_tokens_redacted = True
    return data


def _proxy_cache_get(sandbox_id: str) -> dict | None:
    """The sandbox's newest proxy token, as proxy_info."""
    with _proxy_tokens_lock:
        tokens = _load_proxy_tokens().get(sandbox_id)
    if not tokens:
        return None
    return {"proxy_host": PUBLIC_PROXY_HOST, **tokens[-1]}


def _forget_proxy_tokens(sandbox_id: str) -> None:
    """Revoke every live proxy token of a sandbox that's gone, and forget them."""
    from agent.json_file import save_json

    with _proxy_tokens_lock:
        data = _load_proxy_tokens()
        tokens = data.pop(sandbox_id, [])
        save_json(PROXY_TOKENS_FILE, data, private=True)
    for t in tokens:
        revoke_sandbox_token(t.get("token", ""))


def _new_proxy_info(sandbox_id: str) -> dict:
    from agent.json_file import save_json
    from agent.redact import add_runtime_secret

    info = {"token": issue_sandbox_token(sandbox_id), "issued_at": time.time()}
    # Anyone with it can use coolton's GitHub account through the proxy until it expires,
    # and code in the sandbox can print it.
    add_runtime_secret("SANDBOX_PROXY_TOKEN", info["token"])
    with _proxy_tokens_lock:
        data = _load_proxy_tokens()
        data.setdefault(sandbox_id, []).append(info)
        save_json(PROXY_TOKENS_FILE, data, private=True)
    return {"proxy_host": PUBLIC_PROXY_HOST, **info}


def _fresh_proxy_info(sandbox_id: str) -> dict:
    """The sandbox's proxy token, replaced by a new one once it's getting old. The old
    one isn't revoked: a background job may still be using it, and it expires anyway."""
    info = _proxy_cache_get(sandbox_id)
    if info and time.time() - info.get("issued_at", 0) < TOKEN_REFRESH_AFTER_SECONDS:
        return info
    return _new_proxy_info(sandbox_id)


# How long a sandbox stays up after it's last connected to before E2B pauses it (see
# the module docstring). 1 hour is the most E2B's Hobby plan allows.
SANDBOX_TIMEOUT_SECONDS = 3600


def run_command(sandbox, command: str, **kwargs):
    """sandbox.commands.run, returning the result (stdout, stderr, exit code) even when
    the command fails: E2B raises CommandExitException for a non-zero exit, and its
    message holds only stderr, so a failing test run's output was lost."""
    from e2b.sandbox.commands.command_handle import CommandExitException

    try:
        return sandbox.commands.run(command, **kwargs)
    except CommandExitException as e:
        return e


# The most of each output stream a command whose output size isn't bounded by itself
# (a model-written program, opencode) hands back. E2B buffers all of a command's output
# in this process before returning it, so `yes` in a sandbox would otherwise fill
# coolton's memory and take it down for everyone.
CAPPED_OUTPUT_BYTES = 1_000_000


def cap_output(command: str, limit: int = CAPPED_OUTPUT_BYTES) -> str:
    """`command` with its stdout and stderr each cut to their last `limit` bytes inside
    the sandbox (and a note on stderr when they were). Its exit code is kept."""
    out = f"/tmp/.coolton_out_{uuid.uuid4().hex}"
    return "\n".join([
        "(",
        command,
        f') >{out}.o 2>{out}.e; c=$?',
        f'tail -c {limit} {out}.o; tail -c {limit} {out}.e >&2',
        f'for n in $(stat -c %s {out}.o {out}.e); do [ "$n" -gt {limit} ] && '
        f'{{ echo; echo "(output cut to its last {limit} bytes)"; }} >&2 && break; done',
        f'rm -f {out}.o {out}.e; exit $c',
    ])


def connect_sandbox(sandbox_id: str):
    """Connect to (resuming if paused) a stored sandbox, extending its lifetime."""
    return Sandbox.connect(sandbox_id, timeout=SANDBOX_TIMEOUT_SECONDS)


def _sandbox_template_id() -> str | None:
    """Return the E2B template ID to build sandboxes from, or None for the default image.

    Set via the SANDBOX_TEMPLATE_ID env var or the SANDBOX_TEMPLATE_ID file written by
    build_sandbox_template.py. Falls back to the default E2B image when unset."""
    env_id = os.environ.get("SANDBOX_TEMPLATE_ID")
    if env_id:
        return env_id
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "SANDBOX_TEMPLATE_ID")
        with open(p) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def _proxy_env(proxy_info: dict | None) -> dict:
    """Build the env dict (for E2B `commands.run(envs=...)`) that authenticates gh/git as the
    coolton-agent GitHub user via the host-side proxy, WITHOUT the real PAT ever entering the
    sandbox.

    The sandbox talks to https://ghproxy.tanjim.org (TLS terminated by Caddy) using a short-lived
    per-sandbox token. The proxy rewrites that token to the real PAT on the host and forwards to
    github.com. We alias `gh`/`git`/`curl` so plain `github.com` usage is transparently routed.
    """
    if not proxy_info:
        return {}
    host = proxy_info["proxy_host"]      # e.g. ghproxy.tanjim.org
    tok = proxy_info["token"]            # ephemeral per-sandbox token
    return {
        # gh: custom GH_HOST is treated as GitHub Enterprise, so it sends REST to
        # /api/v3 and GraphQL to /api/graphql; the proxy maps those back to github.com.
        "GH_HOST": host,
        "GH_ENTERPRISE_TOKEN": tok,
        # git: rewrite github.com -> ghproxy.tanjim.org and supply the token via a
        # credential helper so git's anonymous probe gets a 401 and retries with auth.
        "COOLTON_GIT_INSTEADOF": f"https://{host}/",
        "COOLTON_GIT_TOKEN": tok,
        "COOLTON_GIT_USER": "x",
        # Convenience for scripts/curl that hit github.com directly.
        "COOLTON_GH_PROXY_HOST": host,
        "COOLTON_GH_PROXY_TOKEN": tok,
        # User-writable bin holds the `gh` wrapper; keep it ahead of system bins.
        "PATH": "/home/user/bin:/usr/local/bin:/usr/bin:/bin",
    }


_STALE_SANDBOX_MARKERS = (
    "StreamReset",
    "killed",
    "end of life",
    "Sandbox is not running",
    "not found",
    "NotFound",
    "NOT_FOUND",
)


def _is_stale_sandbox_error(e: Exception) -> bool:
    """True if the exception means the sandbox itself is gone (E2B recycled it), as
    opposed to a plain command/file error inside a healthy sandbox."""
    if isinstance(e, SandboxNotFoundException):
        return True
    msg = str(e)
    return any(marker in msg for marker in _STALE_SANDBOX_MARKERS)


def _forget_running(channel_id: str, thread_ts: str) -> None:
    """The thread's sandbox is gone: stop counting it as running, and charging for it."""
    from agent import usage_budget

    with _running_lock:
        _running.discard((channel_id, thread_ts))
    usage_budget.sandbox_stopped(channel_id, thread_ts)


def _recycle_dead_sandbox(channel_id: str, thread_ts: str, sandbox_id: str, error: Exception) -> None:
    logger.warning(f"stored sandbox {sandbox_id} is dead ({error}); recreating")
    try:
        connect_sandbox(sandbox_id).kill()
    except Exception:
        pass
    delete_thread_sandbox_id(channel_id, thread_ts)
    _forget_running(channel_id, thread_ts)
    # This sandbox is gone for good — its github_proxy tokens (github_proxy.py's
    # allowlist maps them to the real PAT until they expire) must not keep working
    # after the sandbox they were issued for no longer exists.
    _forget_proxy_tokens(sandbox_id)


def kill_thread_sandbox(channel_id: str, thread_ts: str) -> None:
    """Tear down this thread's sandbox (if any) and revoke its github_proxy
    token, for when the thread/conversation itself is being deleted —
    distinct from _recycle_dead_sandbox's case of E2B having already killed
    it out from under us. Without this, deleting a web conversation
    (web.conversation_log.delete_conversation) left its sandbox running (and
    its proxy token valid) indefinitely: nothing else ever tears it down once
    the conversation it belonged to is gone. Best-effort and safe to call
    with nothing to clean up; never raises."""
    sandbox_id = get_thread_sandbox_id(channel_id, thread_ts)
    if not sandbox_id:
        return
    try:
        connect_sandbox(sandbox_id).kill()
    except Exception:
        logger.warning("Failed to kill sandbox %s for %s/%s", sandbox_id, channel_id, thread_ts, exc_info=True)
    delete_thread_sandbox_id(channel_id, thread_ts)
    _forget_running(channel_id, thread_ts)
    _forget_proxy_tokens(sandbox_id)


_thread_locks = KeyedLocks()
_in_use: dict[tuple[str, str], int] = {}
# Threads whose sandbox has been connected to or created and not paused since: a turn
# pauses its thread's sandbox at its end only if it's here (pause_if_running), so a
# turn that never touched the sandbox doesn't resume it just to pause it.
_running: set[tuple[str, str]] = set()
_running_lock = threading.Lock()


def _thread_lock(channel_id: str, thread_ts: str):
    return _thread_locks.hold((channel_id, thread_ts))


def _pause_quietly(sandbox, channel_id: str, thread_ts: str) -> None:
    try:
        sandbox.pause()
    except Exception as e:
        logger.warning("Couldn't pause the sandbox for %s/%s: %s", channel_id, thread_ts, e)
    else:
        with _running_lock:
            _running.discard((channel_id, thread_ts))
        from agent import usage_budget

        usage_budget.sandbox_stopped(channel_id, thread_ts)


def pause_if_running(channel_id: str, thread_ts: str) -> bool:
    """pause_if_idle, if this thread's sandbox was used since it was last paused."""
    with _running_lock:
        running = (channel_id, thread_ts) in _running
    return running and pause_if_idle(channel_id, thread_ts)


def held_open(channel_id: str, thread_ts: str) -> bool:
    """A person has control of the desktop, or a countdown that holds the sandbox open (a
    live stream) is running: then only human control's end, that countdown or the end of
    the turn (which cancels it) pauses the sandbox, never another call finishing."""
    from agent import sandbox_keepalive
    from agent.tools import human_control

    return human_control.active(channel_id, thread_ts) or sandbox_keepalive.holding(channel_id, thread_ts)


def holds_sandbox(func):
    """For a tool taking (channel_id, thread_ts, ...) or a RunContext: marks the thread's
    sandbox in use while it runs, so another call finishing (a parallel command, the
    background-job poller) doesn't pause it mid-use. It pauses nothing itself; the end
    of the turn does, as before."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        first = args[0] if args else None
        if hasattr(first, "deps"):
            key = (first.deps.channel_id, first.deps.thread_ts)
        else:
            key = (args[0], args[1]) if len(args) > 1 else (kwargs["channel_id"], kwargs["thread_ts"])
        with sandbox_use(*key) as use:
            use.pause = False
            return func(*args, **kwargs)
    return wrapper


@contextmanager
def sandbox_use(channel_id: str, thread_ts: str):
    """Mark this thread's sandbox in use for the block. Set `.sandbox` on the yielded
    object once there is one; on the way out it's paused if `.pause` is still True and
    no other call is using it any more (that call pauses it when it's done instead)."""
    key = (channel_id, thread_ts)
    use = SimpleNamespace(sandbox=None, pause=True)
    with _thread_lock(*key):
        _in_use[key] = _in_use.get(key, 0) + 1
    try:
        yield use
    finally:
        with _thread_lock(*key):
            left = _in_use.get(key, 1) - 1
            if left:
                _in_use[key] = left
            else:
                _in_use.pop(key, None)
            if not left and use.pause and use.sandbox is not None and not held_open(channel_id, thread_ts):
                _pause_quietly(use.sandbox, channel_id, thread_ts)


@contextmanager
def while_idle(channel_id: str, thread_ts: str):
    """Yields whether no call is using the thread's sandbox, holding its lock for the
    block so none can start meanwhile (pause it inside the block)."""
    with _thread_lock(channel_id, thread_ts):
        yield not _in_use.get((channel_id, thread_ts))


def pause_if_idle(channel_id: str, thread_ts: str, sandbox=None) -> bool:
    """Pause the thread's sandbox (`sandbox`, or the stored one) unless a call is still
    using it or it's held open (held_open). Returns whether it was paused."""
    with while_idle(channel_id, thread_ts) as idle:
        if not idle or held_open(channel_id, thread_ts):
            return False
        if sandbox is None:
            sandbox_id = get_thread_sandbox_id(channel_id, thread_ts)
            if not sandbox_id:
                return False
            try:
                sandbox = connect_sandbox(sandbox_id)
            except Exception as e:
                logger.warning("Couldn't connect to pause the sandbox for %s/%s: %s", channel_id, thread_ts, e)
                return False
        _pause_quietly(sandbox, channel_id, thread_ts)
        return True


class SandboxGone(RuntimeError):
    """The thread has no live sandbox (none stored, or E2B recycled it) and none was made."""


def get_live_sandbox(channel_id: str, thread_ts: str):
    """get_or_create_sandbox for a caller that only wants the thread's existing sandbox
    (the background-job poller: a job can't be in a new one). Raises SandboxGone."""
    return get_or_create_sandbox(channel_id, thread_ts, create=False)


def get_or_create_sandbox(channel_id: str, thread_ts: str, create: bool = True):
    """Return (sandbox, proxy_info) for this thread, guaranteed to be alive.

    If the thread has no stored sandbox, one is created and provisioned. If the stored
    id points at a sandbox E2B already recycled, that id is dropped and a fresh
    provisioned sandbox is created instead (with create=False, SandboxGone is raised
    in both cases). One call at a time per thread, so two parallel calls never create
    two sandboxes.
    """
    from agent import usage_budget

    with _running_lock:
        already_running = (channel_id, thread_ts) in _running
    if already_running and usage_budget.sandbox_lapsed(channel_id, thread_ts):
        already_running = False  # E2B paused it on its own since (coolton's pause failed)
    if not already_running:
        # A person whose sandbox time for today is used up can't start it again
        # (agent.usage_budget); one already running keeps going.
        refusal = usage_budget.sandbox_refusal(usage_budget.sandbox_payer(channel_id, thread_ts))
        if refusal:
            raise RuntimeError(refusal)
    with _thread_lock(channel_id, thread_ts):
        sandbox, proxy_info = _get_or_create_sandbox(channel_id, thread_ts, create)
    with _running_lock:
        _running.add((channel_id, thread_ts))
    usage_budget.sandbox_started(channel_id, thread_ts)
    return sandbox, proxy_info


def _get_or_create_sandbox(channel_id: str, thread_ts: str, create: bool = True):
    sandbox_id = get_thread_sandbox_id(channel_id, thread_ts)
    if sandbox_id:
        try:
            sandbox = connect_sandbox(sandbox_id)
            proxy_info = _fresh_proxy_info(sandbox.sandbox_id)
            try:
                # connect() to a recycled sandbox is lazy; a trivial command forces the
                # lifecycle error out immediately instead of mid-request.
                sandbox.commands.run("echo active", envs=_proxy_env(proxy_info))
            except Exception as e:
                if not _is_stale_sandbox_error(e):
                    raise
                _recycle_dead_sandbox(channel_id, thread_ts, sandbox_id, e)
                sandbox_id = None
            else:
                return sandbox, proxy_info
        except Exception as e:
            if not _is_stale_sandbox_error(e):
                raise
            _recycle_dead_sandbox(channel_id, thread_ts, sandbox_id, e)
            sandbox_id = None
    if not create:
        raise SandboxGone("this thread's sandbox is gone (E2B recycled it, or it never had one)")
    sandbox = Sandbox.create(
        _sandbox_template_id(), timeout=SANDBOX_TIMEOUT_SECONDS, lifecycle={"on_timeout": "pause"},
    )
    try:
        proxy_info = _new_proxy_info(sandbox.sandbox_id)
        provision = _provision_sandbox(sandbox, proxy_info)
        logger.info(f"coolton sandbox provisioned:\n{provision}")
        save_thread_sandbox_id(channel_id, thread_ts, sandbox.sandbox_id)
    except BaseException:
        # Never saved, so nothing would ever pause or kill it.
        try:
            sandbox.kill()
        except Exception:
            logger.warning("Failed to kill unsaved sandbox %s", sandbox.sandbox_id, exc_info=True)
        _forget_proxy_tokens(sandbox.sandbox_id)
        raise
    return sandbox, proxy_info


def _provision_sandbox(sandbox, proxy_info: dict | None = None) -> str:
    """One-time setup for a brand-new coolton sandbox.

    The E2B sandbox base image already ships python3, pip, node, npm, git, curl and the
    gh CLI, so we only configure identities, wire up GitHub access, and install the
    agent-browser CLI here.

    Authentication: coolton's real GitHub token is NEVER written into the sandbox. A host-side
    forward proxy (github_proxy.py, exposed via Caddy as https://ghproxy.tanjim.org) rewrites
    the sandbox's ephemeral per-sandbox token to the real PAT on the host and forwards to
    github.com. The sandbox only ever sees its own short-lived token for ghproxy.tanjim.org."""
    gh_user = os.environ.get("COOLTON_GH_USER", "coolton-agent")
    script = r"""
set -e
echo "==> provisioning coolton sandbox =="
git config --global user.name "__GH_USER__"
git config --global user.email "__GH_USER__@users.noreply.github.com"
git config --global init.defaultBranch main
if [ -n "$COOLTON_GIT_INSTEADOF" ]; then
  # Route all github.com git traffic through the host proxy (TLS, real token injected host-side).
  git config --global url."$COOLTON_GIT_INSTEADOF".insteadOf "https://github.com/"
  # Credential helper supplies the ephemeral sandbox token for ghproxy.tanjim.org.
  git config --global "credential.$COOLTON_GIT_INSTEADOF.helper" ""
  git config --global "credential.$COOLTON_GIT_INSTEADOF.helper" '!f() { echo "username=$COOLTON_GIT_USER"; echo "password=$COOLTON_GIT_TOKEN"; }; f'
  # gh wrapper so the sandbox can just run `gh` against github.com transparently. The sandbox
  # runs as the unprivileged 'user', so the wrapper goes in a user-writable bin on PATH.
  # gh 2.96+ removed the --hostname flag; we set GH_HOST instead (also set by _proxy_env).
  # The token comes from GH_ENTERPRISE_TOKEN (set by _proxy_env) / GH_TOKEN.
  mkdir -p /home/user/bin
  cat > /home/user/bin/gh <<'EOF'
#!/bin/sh
export GH_HOST="${COOLTON_GH_PROXY_HOST:-ghproxy.tanjim.org}"
exec /usr/local/bin/gh "$@"
EOF
  chmod +x /home/user/bin/gh
  # ensure /home/user/bin is ahead of /usr/local/bin on PATH for this session
  export PATH="/home/user/bin:$PATH"
fi
echo "==> common tools (wget, unzip, jq, ...):"
if ! { command -v wget && command -v unzip && command -v jq; } >/dev/null 2>&1; then
  (sudo apt-get update -qq 2>&1 | tail -1 || true)
  (sudo apt-get install -y -qq wget curl unzip zip jq ca-certificates less nano vim-tiny htop file sqlite3 2>&1 | tail -1 || echo "APT_INSTALL_FAILED")
fi
echo "==> versions:"
echo "git:  $(git --version 2>&1)"
echo "node: $(node --version 2>&1)"
echo "npm:  $(npm --version 2>&1)"
echo "gh:   $(gh --version 2>&1 | head -1)"
echo "py:   $(python3 --version 2>&1)"
echo "wget: $(wget --version 2>&1 | head -1)"
echo "jq:   $(jq --version 2>&1)"
echo "==> python data libs (pandas, numpy, duckdb):"
python3 -c "import pandas, numpy, duckdb" 2>/dev/null || sudo pip3 install -q --break-system-packages numpy pandas duckdb 2>&1 | tail -2 || echo "PYLIBS_INSTALL_FAILED"
echo "==> agent-browser CLI (for web browsing):"
command -v agent-browser >/dev/null 2>&1 || sudo npm install -g agent-browser 2>&1 | tail -1 || echo "AGENT_BROWSER_NPM_FAILED"
if command -v agent-browser >/dev/null 2>&1; then
  # Download Chrome for Testing + required browser libs. Non-fatal: doctor can repair later.
  agent-browser install --with-deps >/dev/null 2>&1 || agent-browser install >/dev/null 2>&1 || echo "AGENT_BROWSER_SETUP_FAILED"
  echo "agent-browser: $(agent-browser --version 2>&1 | head -1)"
else
  echo "AGENT_BROWSER_NPM_FAILED"
fi
echo "==> gh api self (authenticated via host proxy):"
gh api user --jq .login 2>&1 || true
""".replace("__GH_USER__", gh_user)
    try:
        result = run_command(sandbox, script, timeout=900, envs=_proxy_env(proxy_info))
        out = []
        if result.stdout:
            out.append(result.stdout)
        if result.stderr:
            out.append("STDERR:\n" + result.stderr)
        out.append(f"provision exit code: {result.exit_code}")
        return "\n".join(out)
    except Exception as e:
        return f"provision error: {e}"


def attachment_filename(name: str, taken: set[str]) -> str:
    """A safe, unused file name in ~/attachments for an attachment called `name`, which
    whoever uploaded it chose: only its last path segment, never "." or a hidden file,
    and "image (2).png" when "image.png" is already taken (every pasted screenshot is
    called image.png). Adds the result to `taken`."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(c for c in base if c.isprintable()).strip().lstrip(".") or "file"
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem:
        stem, ext = base, ""
    candidate, n = base, 1
    while candidate in taken:
        n += 1
        candidate = f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})"
    taken.add(candidate)
    return candidate


def read_capped(sandbox, path: str, max_bytes: int) -> bytes:
    """A sandbox file's bytes, refused before reading when it isn't a regular file (a
    symlink would be followed: one to /dev/zero never ends) or is over `max_bytes`: the
    read is held in coolton's own memory, shared by every user. Raises
    FileNotFoundException when there's no file, ValueError when it's refused."""
    from e2b import FileType

    if os.path.normpath(path).startswith(("/dev/", "/proc/", "/sys/")):
        raise ValueError(f"{path} is a device or kernel file, not a regular file.")
    info = sandbox.files.get_info(path)
    if info.type != FileType.FILE or info.symlink_target:
        raise ValueError(f"{path} isn't a regular file (a directory or a link); copy the file itself there.")
    if (info.size or 0) > max_bytes:
        raise ValueError(f"{path} is {info.size} bytes; the limit here is {max_bytes // (1024 * 1024)} MB.")
    # Streamed and cut off past the limit: the file can be swapped for a bigger one (or
    # grow) after the check above, and a whole read would hold all of it here first.
    stream = sandbox.files.read(path, format="stream")
    data = bytearray()
    try:
        for chunk in stream:
            data += chunk
            if len(data) > max_bytes:  # grew or was replaced since it was checked
                raise ValueError(f"{path} is over {max_bytes // (1024 * 1024)} MB.")
    finally:
        close = getattr(stream, "close", None)
        if close:
            close()
    return bytes(data)
