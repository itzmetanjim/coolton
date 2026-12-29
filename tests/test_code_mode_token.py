"""code_mode's tool-proxy token: its own per run, never the sandbox's shared GitHub proxy
token (which every sandbox command, anyone's, has in its env), and never left registered."""

import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import sys

import requests

import agent.agent  # noqa: F401
import agent.tool_proxy as tool_proxy

agent_mod = sys.modules["agent.agent"]
GH_TOKEN = "shared-gh-proxy-token"


def _setup(monkeypatch, *, write_error=None):
    monkeypatch.setattr(agent_mod, "start_tool_proxy", lambda: None)
    monkeypatch.setattr(tool_proxy, "_registrations", {})  # none left over from other tests

    @contextmanager
    def fake_use(*a):
        yield MagicMock()

    monkeypatch.setattr(agent_mod, "sandbox_use", fake_use)
    issued, revoked, seen = [], [], {}
    monkeypatch.setattr(agent_mod, "issue_sandbox_token",
                        lambda sid: issued.append(f"run-{uuid.uuid4().hex}") or issued[-1])
    monkeypatch.setattr(agent_mod, "revoke_sandbox_token", revoked.append)

    sandbox = MagicMock()
    sandbox.sandbox_id = f"sbx-{uuid.uuid4().hex}"
    if write_error:
        sandbox.files.write.side_effect = write_error

    def fake_run(sbx, cmd, timeout=None, envs=None):
        seen["envs"] = envs
        seen["registered"] = {t: r["sandbox_id"] for t, r in tool_proxy._registrations.items()}
        return SimpleNamespace(stdout="ok", stderr="", exit_code=0)

    monkeypatch.setattr(agent_mod, "run_command", fake_run)
    proxy_info = {"token": GH_TOKEN, "proxy_host": "ghproxy.example"}
    monkeypatch.setattr(agent_mod, "get_or_create_sandbox", lambda c, t: (sandbox, proxy_info))
    ctx = MagicMock()
    ctx.deps.channel_id, ctx.deps.thread_ts, ctx.deps.excluded_tools = "C1", "1.0", None
    return ctx, sandbox, issued, revoked, seen


def test_tools_are_bound_to_a_token_of_the_run_not_the_shared_github_token(monkeypatch):
    ctx, sandbox, issued, revoked, seen = _setup(monkeypatch)

    out = agent_mod.code_mode(ctx, "print(1)")

    assert "Exit Code: 0" in out
    assert GH_TOKEN not in seen["registered"]
    assert seen["registered"] == {issued[0]: sandbox.sandbox_id}
    assert seen["envs"]["AGENT_TOOLS_TOKEN"] == issued[0]
    # Every other sandbox command gets only the GitHub token, not this one.
    assert issued[0] not in agent_mod._proxy_env({"token": GH_TOKEN, "proxy_host": "h"}).values()
    assert revoked == issued
    assert not any(r["sandbox_id"] == sandbox.sandbox_id for r in tool_proxy._registrations.values())


def test_a_failed_setup_leaves_nothing_registered(monkeypatch):
    ctx, sandbox, issued, revoked, _ = _setup(monkeypatch, write_error=RuntimeError("write failed"))

    out = agent_mod.code_mode(ctx, "print(1)")

    assert out.startswith("Error")
    assert not any(r["sandbox_id"] == sandbox.sandbox_id for r in tool_proxy._registrations.values())
    assert revoked == issued


def test_an_expired_registration_is_refused(monkeypatch):
    tool_proxy.start()
    base = f"http://{tool_proxy.LISTEN_HOST}:{tool_proxy.LISTEN_PORT}{tool_proxy.URL_PREFIX}"
    token, sandbox_id = uuid.uuid4().hex, uuid.uuid4().hex
    called = []
    tool_proxy.register_sandbox(sandbox_id, token, SimpleNamespace(),
                                lambda n: (lambda ctx, *a, **k: called.append(a) or "ran"), ["echo_tool"],
                                ttl_seconds=60)
    real = tool_proxy._clock
    monkeypatch.setattr(tool_proxy, "_clock", lambda: real() + 61)
    for _ in range(50):
        try:
            resp = requests.post(f"{base}/{sandbox_id}/echo_tool", json={"args": []},
                                 headers={"Authorization": f"Bearer {token}"}, timeout=5)
            break
        except requests.exceptions.ConnectionError:
            time.sleep(0.05)
    assert resp.status_code == 403
    assert called == []
    assert token not in tool_proxy._registrations
