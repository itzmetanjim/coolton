"""agent.redact.secret_values(): parsing .env for secret-shaped keys, including
quoted values and an "export " prefix — a shell-sourceable .env is valid,
values are often quoted (VAR="abc"), and the bare secret is what actually
shows up in tool output/errors, so a quoted value must be unwrapped before
being registered or it would never match and never get redacted."""

import os

import pytest

from agent import redact


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(redact, "_ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(redact, "_XOXE_TOKENS_PATH", tmp_path / "xoxe_tokens.json")
    # secret_values() also pulls from the real process environment — clear any
    # secret-shaped var so these tests only see what each test's .env writes.
    for k in list(os.environ):
        if any(h in k for h in redact._SECRET_NAME_HINTS):
            monkeypatch.delenv(k, raising=False)
    redact.invalidate_secret_cache()
    yield
    redact.invalidate_secret_cache()


def _write_env(tmp_path, text):
    (tmp_path / ".env").write_text(text)


@pytest.mark.parametrize("env_line,secret", [
    ("SOME_API_KEY=sk-plainvalue", "sk-plainvalue"),
    ('SOME_API_KEY="sk-quotedvalue"', "sk-quotedvalue"),
    ("SOME_API_KEY='sk-singlequoted'", "sk-singlequoted"),
    ("export SOME_API_KEY=sk-exportedvalue", "sk-exportedvalue"),
    ('export SOME_API_KEY="sk-both"', "sk-both"),
    ("SOME_API_KEY = sk-spaced ", "sk-spaced"),
])
def test_env_file_secrets_are_redacted(tmp_path, env_line, secret):
    _write_env(tmp_path, env_line + "\n")
    assert redact.redact(f"leaked {secret} here") == "leaked *** here"


def test_non_secret_key_is_left_alone(tmp_path):
    _write_env(tmp_path, "SOME_OTHER_VAR=not-a-secret\n")
    assert redact.redact("mentions not-a-secret here") == "mentions not-a-secret here"


def test_secrets_coolton_makes_or_decrypts_while_running_are_redacted(tmp_path, monkeypatch):
    """Neither in the environment nor .env: a sandbox's GitHub proxy token (anyone with it
    can use coolton's GitHub account until it expires, and code in the sandbox can print
    it) and someone's own API key once it's decrypted."""
    from agent import byok_store, sandbox_helpers

    monkeypatch.setattr(sandbox_helpers, "issue_sandbox_token", lambda sandbox_id: "sbx-proxy-token-0123456789abcdef")
    token = sandbox_helpers._new_proxy_info("sandbox-1")["token"]

    monkeypatch.setattr(byok_store, "BYOK_STORE_FILE", str(tmp_path / "byok_store.json"))
    monkeypatch.setattr(byok_store, "BYOK_KEY_FILE", str(tmp_path / "byok_key.bin"))
    monkeypatch.delenv(byok_store.BYOK_ENV_KEY, raising=False)
    ep_id = byok_store.add_endpoint("U1", "mine", "https://api.example.com/v1", "sk-users-own-key-9876543210", "m")
    key = byok_store.get_endpoint_decrypted("U1", ep_id)["api_key"]

    out = redact.redact(f"env: COOLTON_GIT_TOKEN={token} OPENAI_API_KEY={key}")
    assert token not in out and key not in out and out.count("***") == 2


def test_cooltonusers_browser_session_is_redacted(tmp_path):
    """Its xoxc- token and d cookie together control cooltonUser's account, and neither
    name says KEY or TOKEN."""
    _write_env(tmp_path, "COOLTON_USER_XOXC=xoxc-1234-abcdefgh\nCOOLTON_USER_XOXD=xoxd-cookie%2Fvalue\n")
    assert redact.redact("c=xoxc-1234-abcdefgh d=xoxd-cookie%2Fvalue") == "c=*** d=***"
