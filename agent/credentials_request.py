"""Asking the person for credentials (API keys, tokens) without the model ever seeing them
(request_credentials_tool).

coolton posts an ephemeral message to the person listing what it wants, with a green
button that opens a modal (one optional field per credential) and a button that declines
them all. What they enter goes straight into the thread's sandbox, as `export NAME=...`
lines in CREDENTIALS_FILE (owner-only), and into agent.redact, so a command that prints a
value shows it redacted. The model only ever learns which names were given. The tool waits
(wait_for) until the person answers, the turn is stopped, or WAIT_SECONDS pass.

Requests live in memory only: a restart forgets them, and a button from before it says so.
The values given stay redacted across restarts: they're also kept encrypted in
SECRETS_FILE (owner-only, KEPT_DAYS) and handed back to agent.redact at startup
(restore_redaction, from app.py).
"""
from __future__ import annotations

import logging
import re
import shlex
import threading
import time
import uuid

logger = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
MAX_CREDENTIALS = 10
MAX_DESCRIPTION = 150
MAX_VALUE_CHARS = 3000  # Slack's plain_text_input max
WAIT_SECONDS = 600
CREDENTIALS_DIR = "/home/user/.coolton"
CREDENTIALS_FILE = f"{CREDENTIALS_DIR}/credentials.env"

# Button values and the modal's private_metadata: signed, so only coolton's own buttons count.
PURPOSE = "credentials-request"
OPEN_ACTION = "credentials_open"
DECLINE_ACTION = "credentials_decline"
SUBMIT_CALLBACK = "credentials_submit"

SECRETS_FILE = "credential_secrets.json"
SECRETS_KEY_FILE = "credential_secrets.key"
SECRETS_ENV_KEY = "COOLTON_CREDENTIALS_KEY"
KEPT_DAYS = 30
MAX_KEPT = 300

_lock = threading.Lock()
_pending: dict[str, dict] = {}
_secrets_lock = threading.Lock()


def _fernet():
    from agent.secret_box import fernet

    return fernet(SECRETS_ENV_KEY, SECRETS_KEY_FILE, b"coolton-credentials-salt")


def _remember_for_redaction(values: dict[str, str]) -> None:
    """Redact `values` now, and after a restart too (restore_redaction)."""
    from agent.json_file import load_json, save_json
    from agent.redact import add_runtime_secret

    for name, value in values.items():
        add_runtime_secret(f"CREDENTIAL_{name}", value)
    try:
        f = _fernet()
        with _secrets_lock:
            kept = load_json(SECRETS_FILE, default=list, kind=list)
            now = time.time()
            kept = [e for e in kept if now - e.get("at", 0) < KEPT_DAYS * 86400]
            kept += [{"name": n, "value": f.encrypt(v.encode()).decode(), "at": now} for n, v in values.items()]
            save_json(SECRETS_FILE, kept[-MAX_KEPT:], private=True)
    except Exception:
        logger.exception("Couldn't keep requested credentials for redaction after a restart")


def restore_redaction() -> int:
    """Hand the credentials people gave in the last KEPT_DAYS back to agent.redact (at
    startup: its list is in memory only). Returns how many."""
    from agent.json_file import load_json
    from agent.redact import add_runtime_secret

    try:
        with _secrets_lock:
            kept = load_json(SECRETS_FILE, default=list, kind=list)
        if not kept:
            return 0
        f = _fernet()
    except Exception:
        logger.exception("Couldn't read the kept credentials for redaction")
        return 0
    now, count = time.time(), 0
    for e in kept:
        if now - e.get("at", 0) >= KEPT_DAYS * 86400:
            continue
        try:
            add_runtime_secret(f"CREDENTIAL_{e.get('name', '')}", f.decrypt(e["value"].encode()).decode())
            count += 1
        except Exception:
            continue
    return count


def validate(credentials: list[dict]) -> tuple[list[tuple[str, str]], str]:
    """(name, description) pairs, or an error message."""
    if not credentials:
        return [], "ask for at least one credential"
    if len(credentials) > MAX_CREDENTIALS:
        return [], f"ask for at most {MAX_CREDENTIALS} credentials at once"
    out, seen = [], set()
    for c in credentials:
        name = str((c or {}).get("name") or "").strip()
        desc = " ".join(str((c or {}).get("description") or "").split())[:MAX_DESCRIPTION]
        if not NAME_RE.match(name):
            return [], (f"{name!r} isn't a valid name: use an environment variable name in capitals, "
                        "like OPENAI_API_KEY")
        if name in seen:
            return [], f"{name} is listed twice"
        seen.add(name)
        out.append((name, desc))
    return out, ""


def create(channel_id: str, thread_ts: str, user_id: str, credentials: list[tuple[str, str]], reason: str = "") -> str:
    request_id = uuid.uuid4().hex[:12]
    with _lock:
        now = time.time()
        for rid in [r for r, p in _pending.items() if now - p["created_at"] > WAIT_SECONDS * 2]:
            _pending.pop(rid, None)
        _pending[request_id] = {
            "channel_id": channel_id, "thread_ts": thread_ts, "user_id": user_id,
            "credentials": list(credentials), "reason": reason, "created_at": now,
            "event": threading.Event(), "result": None, "response_url": "",
        }
    return request_id


def get(request_id: str) -> dict | None:
    with _lock:
        return _pending.get(request_id)


def _token(request_id: str, user_id: str) -> str:
    from agent import signing

    return signing.sign(PURPOSE, {"r": request_id, "u": user_id})


def check_token(token: str, user_id: str) -> dict | None:
    """The pending request a button or modal belongs to, if `user_id` is the person it asks."""
    from agent import signing

    payload = signing.verify(PURPOSE, token or "") or {}
    if not payload or payload.get("u") != user_id:
        return None
    request = get(payload.get("r", ""))
    if request is None or request["user_id"] != user_id or request["result"] is not None:
        return None
    return {**request, "id": payload["r"]}


def _listing(credentials: list[tuple[str, str]]) -> str:
    return "\n".join(f"`{name}`: {desc}" if desc else f"`{name}`" for name, desc in credentials)


def prompt_text(request_id: str) -> str:
    request = get(request_id) or {}
    text = f"<@{request.get('user_id', '')}> Coolton has requested the following credentials:\n"
    text += _listing(request.get("credentials") or [])
    if request.get("reason"):
        text += f"\n_Why: {request['reason']}_"
    return text


def prompt_blocks(request_id: str) -> list[dict]:
    request = get(request_id) or {}
    token = _token(request_id, request.get("user_id", ""))
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": prompt_text(request_id)}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            "Only you can see this. What you enter goes straight into this thread's sandbox; "
            "coolton's AI never sees the values."}]},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": OPEN_ACTION, "style": "primary",
             "text": {"type": "plain_text", "text": "Enter credentials"}, "value": token},
            {"type": "button", "action_id": DECLINE_ACTION,
             "text": {"type": "plain_text", "text": "Decline all"}, "value": token},
        ]},
    ]


def modal(request_id: str) -> dict:
    request = get(request_id) or {}
    blocks: list[dict] = [{"type": "context", "elements": [{"type": "mrkdwn", "text":
        "Fill in any or all of them; leave the rest empty to decline those. The values are saved only "
        f"in this thread's sandbox (`{CREDENTIALS_FILE}`), never shown to coolton's AI and redacted "
        "from its output. Anyone coolton works for in this thread can use that sandbox, so only enter "
        "credentials you're fine with being used there."}]}]
    for name, desc in request.get("credentials") or []:
        block = {
            "type": "input", "block_id": f"cred_{name}", "optional": True,
            "label": {"type": "plain_text", "text": name[:2000]},
            "element": {"type": "plain_text_input", "action_id": "value", "max_length": MAX_VALUE_CHARS},
        }
        if desc:
            block["hint"] = {"type": "plain_text", "text": desc}
        blocks.append(block)
    return {
        "type": "modal", "callback_id": SUBMIT_CALLBACK,
        "private_metadata": _token(request_id, request.get("user_id", "")),
        "title": {"type": "plain_text", "text": "Credentials"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def values_from_view(view: dict, credentials: list[tuple[str, str]]) -> dict[str, str]:
    state = (view.get("state") or {}).get("values") or {}
    out = {}
    for name, _ in credentials:
        value = ((state.get(f"cred_{name}") or {}).get("value") or {}).get("value") or ""
        value = value.strip()
        if value:
            out[name] = value
    return out


def _write_to_sandbox(channel_id: str, thread_ts: str, values: dict[str, str]) -> None:
    """Merge `values` into CREDENTIALS_FILE in the thread's sandbox (owner-only). Raises."""
    from agent.sandbox_helpers import get_or_create_sandbox, run_command, sandbox_use

    with sandbox_use(channel_id, thread_ts):
        sandbox, _ = get_or_create_sandbox(channel_id, thread_ts)
        existing: dict[str, str] = {}
        try:
            for line in sandbox.files.read(CREDENTIALS_FILE).splitlines():
                m = re.match(r"^export ([A-Z][A-Z0-9_]*)=(.*)$", line)
                if m:
                    existing[m.group(1)] = m.group(2)
        except Exception:
            pass  # no file yet
        existing.update({name: shlex.quote(value) for name, value in values.items()})
        body = "".join(f"export {name}={quoted}\n" for name, quoted in existing.items())
        run_command(sandbox, f"mkdir -p {CREDENTIALS_DIR} && chmod 700 {CREDENTIALS_DIR} && "
                             f"touch {CREDENTIALS_FILE} && chmod 600 {CREDENTIALS_FILE}", timeout=30)
        sandbox.files.write(CREDENTIALS_FILE, body.encode())


def _finish(request_id: str, result: dict) -> None:
    with _lock:
        request = _pending.get(request_id)
        if request is None or request["result"] is not None:
            return
        request["result"] = result
    request["event"].set()


def submit(request_id: str, values: dict[str, str]) -> str:
    """Store what the person entered. Returns an error message, or "" on success."""
    request = get(request_id)
    if request is None or request["result"] is not None:
        return "this request has already ended"
    if values:
        _remember_for_redaction(values)
        try:
            _write_to_sandbox(request["channel_id"], request["thread_ts"], values)
        except Exception as e:
            logger.exception("Couldn't save requested credentials into the sandbox for %s/%s",
                             request["channel_id"], request["thread_ts"])
            return f"couldn't save them into coolton's sandbox ({type(e).__name__}); try again"
    names = [name for name, _ in request["credentials"]]
    _finish(request_id, {"provided": [n for n in names if n in values],
                         "declined": [n for n in names if n not in values]})
    return ""


def decline(request_id: str) -> None:
    request = get(request_id)
    if request is not None:
        _finish(request_id, {"provided": [], "declined": [n for n, _ in request["credentials"]]})


def set_response_url(request_id: str, url: str) -> None:
    with _lock:
        if request_id in _pending and url:
            _pending[request_id]["response_url"] = url


def update_prompt(response_url: str, text: str, blocks: list[dict] | None = None) -> None:
    """Replace the ephemeral prompt (its buttons gone) through a click's response_url."""
    if not response_url:
        return
    import requests

    try:
        payload = {"replace_original": True, "response_type": "ephemeral", "text": text}
        if blocks:
            payload["blocks"] = blocks
        requests.post(response_url, json=payload, timeout=10)
    except Exception:
        logger.warning("Couldn't update a credentials prompt")


def wait_for(request_id: str, should_stop, timeout: float | None = None) -> dict | None:
    """The person's answer ({"provided": [...], "declined": [...]}), or None if the turn was
    stopped or nobody answered in time (the request is then withdrawn)."""
    request = get(request_id)
    if request is None:
        return None
    deadline = time.monotonic() + (WAIT_SECONDS if timeout is None else timeout)
    while time.monotonic() < deadline:
        if request["event"].wait(timeout=1.0):
            break
        if should_stop():
            break
    with _lock:
        _pending.pop(request_id, None)
    return request["result"]
