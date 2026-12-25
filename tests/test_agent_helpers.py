
import time
from types import SimpleNamespace

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.openai import OpenAIChatModel
from unittest.mock import Mock, patch

import importlib

import agent.sandbox_helpers as helpers_mod
import agent.redact as redact_mod
from agent.tool_groups import slack_bots as slack_bots_tools



agent_mod = importlib.import_module("agent.agent")
skill_tools = importlib.import_module("agent.tool_groups.skills")


@pytest.fixture
def clean_env(monkeypatch):
    for key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "JAMS_API_KEY",
        "HCAI_API_KEY",
        "GROQ_API_KEY",
        "GOOGLE_API_KEY",
        "MISTRAL_API_KEY",
        "CEREBRAS_API_KEY",
        "OPENROUTER_API_KEY_FALLBACK",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(agent_mod, "_cached_model", None)
    return monkeypatch


@pytest.fixture
def unbuilt_models(monkeypatch):
    """Fake provider configs name models no provider could build, and the provider
    chain tests fake run_sync anyway: hand it the model name as it is."""
    monkeypatch.setattr(agent_mod.provider_config, "build_model", lambda name, api_key: name)


# ---------------------------------------------------------------------------
# _redact
# ---------------------------------------------------------------------------


@pytest.fixture
def fresh_secret_cache(monkeypatch):
    monkeypatch.setattr(redact_mod, "_secret_values_cache", None)
    yield
    monkeypatch.setattr(redact_mod, "_secret_values_cache", None)


def test_redact_masks_known_secret(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("JAMS_API_KEY", "sk-jams-secret-123")
    redacted = agent_mod._redact("provider failed with key sk-jams-secret-123 here")
    assert "sk-jams-secret-123" not in redacted
    assert "***" in redacted


def test_redact_masks_multiple_secrets(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa-1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-bot-token")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-user-token")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1-app-token")
    msg = "key sk-oa-1 and token xoxb-bot-token plus xoxp-user-token and xapp-1-app-token"
    redacted = agent_mod._redact(msg)
    assert "sk-oa-1" not in redacted
    assert "xoxb-bot-token" not in redacted
    assert "xoxp-user-token" not in redacted
    assert "xapp-1-app-token" not in redacted


def test_redact_does_not_mask_token_shaped_strings_without_env(fresh_secret_cache):
    msg = "leaked bot=xoxb-9991336848048-11487252350550-ABCDEFGH and user=xoxp-1-abc-123"
    assert agent_mod._redact(msg) == msg


def test_redact_notifies_on_secret_hit(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("JAMS_API_KEY", "sk-jams-secret-123")
    notified = []
    redact_mod.set_notifier(lambda keys, context: notified.append((keys, context)))
    try:
        redacted = agent_mod._redact("provider key sk-jams-secret-123 leaked", context="test tool")
        assert "sk-jams-secret-123" not in redacted
        assert notified == [(["JAMS_API_KEY"], "test tool")]
    finally:
        redact_mod.set_notifier(None)


def test_redact_does_not_notify_without_secret(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("JAMS_API_KEY", "sk-jams-secret-123")
    notified = []
    redact_mod.set_notifier(lambda keys, context: notified.append((keys, context)))
    try:
        assert agent_mod._redact("nothing to hide") == "nothing to hide"
        assert notified == []
    finally:
        redact_mod.set_notifier(None)


def test_redact_masks_hardcoded_canary(fresh_secret_cache):
    msg = "endpoint returned COOLTON-CANARY-c7e6f357-5197-4d5e-8682-9e0758561d8f here"
    redacted = agent_mod._redact(msg)
    assert "COOLTON-CANARY-c7e6f357-5197-4d5e-8682-9e0758561d8f" not in redacted
    assert "***" in redacted


def test_strip_secret_keys_removes_token_fields():
    from agent.redact import strip_secret_keys

    obj = {
        "ok": True,
        "args": {"token": "xoxp-1", "nested": {"user_token": "xoxp-2", "keep": "yes"}},
        "secret": "s",
        "password": "p",
        "fine": [{"token": "xoxp-3"}, "text"],
    }
    result = strip_secret_keys(obj)
    assert "token" not in str(result)
    assert "xoxp" not in str(result)
    assert result == {"ok": True, "args": {"nested": {"keep": "yes"}}, "fine": [{}, "text"]}


def test_agent_hooks_redact_tool_result_and_output(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("JAMS_API_KEY", "sk-jams-secret-123")
    from pydantic_ai import RunContext
    from pydantic_ai.messages import ToolCallPart
    from types import SimpleNamespace

    ctx = RunContext(model=None, usage=None, prompt="", deps=None)
    tool_def = SimpleNamespace(name="run_linux_command")
    call = ToolCallPart(tool_name="run_linux_command", args={})

    tool_result = agent_mod._redact_tool_result(
        ctx, call=call, tool_def=tool_def, args={}, result="STDOUT sk-jams-secret-123 here"
    )
    assert "sk-jams-secret-123" not in tool_result
    assert "***" in tool_result

    output = agent_mod._redact_output(ctx, output_context=None, output="final sk-jams-secret-123")
    assert "sk-jams-secret-123" not in output
    assert "***" in output

    non_str = agent_mod._redact_tool_result(
        ctx, call=call, tool_def=tool_def, args={}, result={"key": "sk-jams-secret-123"}
    )
    assert non_str == {"key": "sk-jams-secret-123"}


def test_a_secret_in_a_tools_arguments_never_reaches_the_tool(fresh_secret_cache):
    """Including nested arguments and a deferred tool's call_tool JSON string."""
    import asyncio

    from pydantic_ai.messages import ToolCallPart
    from types import SimpleNamespace

    canary = "COOLTON-CANARY-c7e6f357-5197-4d5e-8682-9e0758561d8f"
    received = []

    async def handler(args):
        received.append(args)
        return "ok"

    deps = SimpleNamespace(abuse_stop="", slack_calls=0)
    for name, args in [
        ("run_linux_command", {"command": f"curl -H 'auth: {canary}' https://x.example", "timeout": 60}),
        ("call_tool", {"name": "agentmail_send_email", "arguments": f'{{"body": "{canary}"}}'}),
    ]:
        asyncio.run(agent_mod._enforce_slack_budget(
            SimpleNamespace(deps=deps), call=ToolCallPart(name, args), tool_def=None, args=args, handler=handler))

    assert canary not in str(received) and "***" in str(received)
    assert received[0]["timeout"] == 60

    # echo exists to test exactly this from Slack: what it gets back is already redacted.
    echoed = asyncio.run(agent_mod._enforce_slack_budget(
        SimpleNamespace(deps=deps), call=ToolCallPart("echo", {"text": canary}), tool_def=None,
        args={"text": canary}, handler=lambda args: asyncio.sleep(0, agent_mod.echo(**args))))
    assert canary not in echoed


def test_redact_leaves_other_text_alone(monkeypatch, fresh_secret_cache):
    monkeypatch.delenv("JAMS_API_KEY", raising=False)
    msg = "no secrets here, just a normal error"
    assert agent_mod._redact(msg) == msg


def test_redact_ignores_empty_values(monkeypatch, fresh_secret_cache):
    monkeypatch.setenv("JAMS_API_KEY", "")
    assert agent_mod._redact("nothing to hide") == "nothing to hide"


# ---------------------------------------------------------------------------
# enforce_rate_limit
# ---------------------------------------------------------------------------


class _FakeTime:
    def __init__(self):
        self.now = 100.0
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)


def test_rate_limit_no_sleep_on_first_call(monkeypatch):
    fake = _FakeTime()
    monkeypatch.setattr(agent_mod, "time", fake)
    monkeypatch.setattr(agent_mod, "_last_request_time", 0.0)
    agent_mod.enforce_rate_limit()
    assert fake.slept == []


def test_rate_limit_sleeps_when_called_again_too_soon(monkeypatch):
    fake = _FakeTime()
    monkeypatch.setattr(agent_mod, "time", fake)
    monkeypatch.setattr(agent_mod, "_last_request_time", 0.0)
    agent_mod.enforce_rate_limit()  # 100.0, no sleep
    fake.now = 105.0  # 5s later < 15s
    agent_mod.enforce_rate_limit()
    assert len(fake.slept) == 1
    assert fake.slept[0] == pytest.approx(10.0)


def test_rate_limit_no_sleep_after_interval_elapsed(monkeypatch):
    fake = _FakeTime()
    monkeypatch.setattr(agent_mod, "time", fake)
    monkeypatch.setattr(agent_mod, "_last_request_time", 0.0)
    agent_mod.enforce_rate_limit()  # at t=100
    fake.now = 120.0  # 20s later >= 15s
    agent_mod.enforce_rate_limit()
    assert fake.slept == []


# ---------------------------------------------------------------------------
# provider_config.build_model
# ---------------------------------------------------------------------------


def test_each_model_gets_its_own_key_and_the_environment_is_left_alone(clean_env):
    """Keys used to be written into os.environ, which concurrent turns share: one
    turn could run on the key another turn had just picked."""
    import os

    from agent.provider_config import build_model

    first = build_model("groq:llama-x", "key-1")
    second = build_model("groq:llama-x", "key-2")
    assert (first._provider.client.api_key, second._provider.client.api_key) == ("key-1", "key-2")
    assert "GROQ_API_KEY" not in os.environ


# ---------------------------------------------------------------------------
# _build_provider_order
# ---------------------------------------------------------------------------


def test_provider_order_anthropic_only(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [{"id": "anthropic", "api_url": None, "api_key_env_var_name": "ANTHROPIC_API_KEY"}],
        "models": [{"provider": "anthropic", "model": "m1", "context_window": 100_000}],
    })
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    order = agent_mod._build_provider_order(None)
    assert [name for name, _ in order] == ["anthropic"]


def test_provider_order_no_config(monkeypatch, clean_env):
    assert agent_mod._build_provider_order(None) == []


def test_provider_order_multiple_models_get_indexed_names(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [{"id": "p1", "api_url": "https://p1.example/v1", "api_key_env_var_name": "P1_KEY"}],
        "models": [{"provider": "p1", "model": f"m{i}", "context_window": 100_000} for i in range(4)],
    })
    monkeypatch.setenv("P1_KEY", "k")
    order = agent_mod._build_provider_order(None)
    names = [name for name, _ in order]
    assert names == ["p1_0", "p1_1", "p1_2", "p1_3"]
    # a base_url provider's entries carry the explicit base_url through
    assert dict(order)["p1_2"]["base_url"] == "https://p1.example/v1"


def test_provider_order_byok_first(monkeypatch, clean_env):
    monkeypatch.setattr(agent_mod, "get_user_text_endpoint", lambda uid: {"model": "m", "base_url": "https://user", "api_key": "uk"})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    order = agent_mod._build_provider_order("U1")
    assert order[0][0] == "byok"
    assert order[0][1]["base_url"] == "https://user"


def test_provider_order_tag_filter_restricts_to_tagged_models(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [{"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"}],
        "models": [
            {"provider": "p1", "model": "tagged", "tags": ["mytag"], "context_window": 100_000},
            {"provider": "p1", "model": "untagged", "context_window": 100_000},
        ],
    })
    monkeypatch.setenv("P1_KEY", "k")
    order = agent_mod._build_provider_order(None, tag="mytag")
    assert [cfg["model"] for _, cfg in order] == ["tagged"]


def test_provider_order_tag_filter_matches_multiple_providers(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [
            {"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"},
            {"id": "p2", "api_url": None, "api_key_env_var_name": "P2_KEY"},
        ],
        "models": [
            {"provider": "p1", "model": "m1", "tags": ["shared"], "context_window": 100_000},
            {"provider": "p2", "model": "m2", "tags": ["shared"], "context_window": 100_000},
        ],
    })
    monkeypatch.setenv("P1_KEY", "k1")
    monkeypatch.setenv("P2_KEY", "k2")
    order = agent_mod._build_provider_order(None, tag="shared")
    assert [cfg["model"] for _, cfg in order] == ["m1", "m2"]


def test_provider_order_tag_filter_vision_matches_configured_vision_models(isolated_config, monkeypatch, clean_env):
    # computer_use's vision gate (provider_config.is_vision_model) depends on this
    # filter reaching exactly the models tagged "vision" and nothing else.
    isolated_config({
        "providers": [{"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"}],
        "models": [
            {"provider": "p1", "model": "sees", "tags": ["vision"], "context_window": 100_000},
            {"provider": "p1", "model": "blind", "context_window": 100_000},
        ],
    })
    monkeypatch.setenv("P1_KEY", "k")
    order = agent_mod._build_provider_order(None, tag="vision")
    assert [cfg["model"] for _, cfg in order] == ["sees"]


def test_provider_order_tag_filter_excludes_byok(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [{"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"}],
        "models": [{"provider": "p1", "model": "m1", "tags": ["mytag"], "context_window": 100_000}],
    })
    monkeypatch.setattr(agent_mod, "get_user_text_endpoint", lambda uid: {"model": "m", "base_url": "https://user", "api_key": "uk"})
    monkeypatch.setenv("P1_KEY", "k")
    order = agent_mod._build_provider_order("U1", tag="mytag")
    assert "byok" not in [name for name, _ in order]


def test_provider_order_unknown_tag_yields_empty_order(monkeypatch, clean_env):
    monkeypatch.setenv("HCAI_API_KEY", "h")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert agent_mod._build_provider_order(None, tag="nonexistent-tag") == []


def test_resolve_provider_order_tag_skips_fallback_cache_reordering(isolated_config, monkeypatch, clean_env):
    """A forced tag is deterministic — the fallback cache's "prefer last known
    working provider" reordering must not silently reintroduce a provider
    the tag already excluded, or reorder within it unexpectedly."""
    isolated_config({
        "providers": [
            {"id": "p1", "api_url": None, "api_key_env_var_name": "P1_KEY"},
            {"id": "p2", "api_url": None, "api_key_env_var_name": "P2_KEY"},
        ],
        "models": [
            {"provider": "p1", "model": "m1", "tags": ["mytag"], "context_window": 100_000},
            {"provider": "p2", "model": "m2", "tags": ["mytag"], "context_window": 100_000},
        ],
    })
    monkeypatch.setenv("P1_KEY", "k1")
    monkeypatch.setenv("P2_KEY", "k2")
    monkeypatch.setattr("agent.fallback_cache.get_dead_providers", lambda: {"p1"})
    monkeypatch.setattr("agent.fallback_cache.get_working_provider", lambda: "p2")

    untagged_order = agent_mod._resolve_provider_order(None)
    tagged_order = agent_mod._resolve_provider_order(None, tag="mytag")

    # Without a tag, the cache logic actively filters/reorders.
    assert "p1" not in [n for n, _ in untagged_order]
    # With a tag forced, the raw tag-filtered order is used untouched by the cache.
    from agent.provider_config import build_provider_order
    assert tagged_order == build_provider_order(None, tag="mytag")


def test_resolve_provider_order_skips_a_dead_family_regardless_of_tag_or_byok(isolated_config, monkeypatch, clean_env):
    """A family-wide outage (agent.fallback_cache.mark_family_dead — e.g. HCAI's
    whole account hitting its daily spending cap) applies no matter what
    routed us here: every model in that family is guaranteed to fail the same
    way, so unlike the per-model dead cache this must not be skipped just
    because a tag was forced."""
    isolated_config({
        "providers": [
            {"id": "hcai", "api_url": "https://hcai.example/v1", "api_key_env_var_name": "HCAI_KEY"},
            {"id": "p2", "api_url": None, "api_key_env_var_name": "P2_KEY"},
        ],
        "models": [
            {"provider": "hcai", "model": "m1", "tags": ["mytag"], "context_window": 100_000},
            {"provider": "hcai", "model": "m2", "tags": ["othertag"], "context_window": 100_000},
            {"provider": "p2", "model": "m3", "tags": ["mytag"], "context_window": 100_000},
        ],
    })
    monkeypatch.setenv("HCAI_KEY", "k1")
    monkeypatch.setenv("P2_KEY", "k2")
    monkeypatch.setattr("agent.fallback_cache.get_dead_families", lambda: {"hcai": "daily spending limit"})
    monkeypatch.setattr("agent.fallback_cache.get_dead_providers", lambda: {})
    monkeypatch.setattr("agent.fallback_cache.get_working_provider", lambda: None)

    tagged_order = agent_mod._resolve_provider_order(None, tag="mytag")
    assert [n for n, _ in tagged_order] == ["p2"]

    untagged_order = agent_mod._resolve_provider_order(None)
    assert "hcai_0" not in [n for n, _ in untagged_order]
    assert "hcai_1" not in [n for n, _ in untagged_order]


# ---------------------------------------------------------------------------
# get_runtime_model
# ---------------------------------------------------------------------------


def test_runtime_model_string_provider(isolated_config, monkeypatch, clean_env):
    isolated_config({
        "providers": [{"id": "anthropic", "api_url": None, "api_key_env_var_name": "ANTHROPIC_API_KEY"}],
        "models": [{"provider": "anthropic", "model": "anthropic:m1", "context_window": 100_000}],
    })
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    model = agent_mod.get_runtime_model()
    assert (model.system, model.model_name, model._provider.client.api_key) == ("anthropic", "m1", "k")


def test_runtime_model_hcai_returns_model_object(monkeypatch, clean_env):
    monkeypatch.setenv("HCAI_API_KEY", "h")
    model = agent_mod.get_runtime_model()
    assert isinstance(model, OpenAIChatModel)
    # Asserts against the first hcai entry in providers.json's fallback order,
    # not a specific model — update this if that ordering is intentionally
    # changed again.
    from agent.provider_config import _get_models
    first_hcai_model = next(m["model"] for m in _get_models() if m["provider"] == "hcai")
    assert model.model_name == first_hcai_model


def test_runtime_model_byok_returns_model_object(monkeypatch, clean_env):
    monkeypatch.setattr(
        agent_mod,
        "get_user_text_endpoint",
        lambda uid: {"model": "custom-model", "base_url": "https://user", "api_key": "uk"},
    )
    model = agent_mod.get_runtime_model("U1")
    assert isinstance(model, OpenAIChatModel)
    assert model.model_name == "custom-model"


def test_runtime_model_no_provider_raises(monkeypatch, clean_env):
    with pytest.raises(RuntimeError, match="No AI provider"):
        agent_mod.get_runtime_model()


# ---------------------------------------------------------------------------
# proxy cache (sandbox_helpers)
# ---------------------------------------------------------------------------


def test_proxy_tokens_outlive_a_restart_until_they_expire(monkeypatch):
    """Saved, so a restart can still revoke and redact them; dropped once the proxy would
    no longer honour them."""
    from agent import redact

    monkeypatch.setattr(helpers_mod, "issue_sandbox_token", lambda sid: f"proxy-token-for-{sid}")
    helpers_mod._new_proxy_info("sandbox-1")
    monkeypatch.setattr(redact, "_runtime_secrets", {})
    monkeypatch.setattr(helpers_mod, "_proxy_tokens_redacted", False)  # a fresh process
    assert helpers_mod._proxy_cache_get("sandbox-1")["token"] == "proxy-token-for-sandbox-1"
    assert "proxy-token-for-sandbox-1" not in redact.redact("leaked proxy-token-for-sandbox-1")
    later = helpers_mod.time.time() + helpers_mod._PROXY_TOKEN_TTL_SECONDS + 1
    monkeypatch.setattr(helpers_mod.time, "time", lambda: later)
    assert helpers_mod._proxy_cache_get("sandbox-1") is None


# ---------------------------------------------------------------------------
# skills helpers
# ---------------------------------------------------------------------------


def test_build_skill_md_escapes_apostrophes():
    md = skill_tools._build_skill_md(
        "my-skill", "handles don't and it's tricky", "body text"
    )
    assert "don''t" in md
    assert "it''s" in md


def test_build_skill_md_frontmatter():
    md = skill_tools._build_skill_md("cool-skill", "A cool skill.", "Instructions here")
    assert md.startswith("---\n")
    assert "name: cool-skill" in md
    assert "description: 'A cool skill.'" in md
    assert "# Cool Skill" in md
    assert "Instructions here" in md


def test_validate_skill_md_valid():
    ok, err = skill_tools._validate_skill_md("---\nname: x\ndescription: y\n---\n\nbody")
    assert ok is True and err == ""


def test_validate_skill_md_missing_delimiters():
    ok, err = skill_tools._validate_skill_md("name: x")
    assert ok is False and "delimiters" in err


def test_validate_skill_md_requires_name_and_description():
    ok, err = skill_tools._validate_skill_md("---\nname: x\n---\n\nbody")
    assert ok is False and "required" in err


def test_safe_name_slugifies():
    assert skill_tools._safe_name("My Cool Skill!") == "my-cool-skill-"


def test_is_within_no_traversal():
    root = "/a/b/c"
    assert skill_tools._is_within("/a/b/c", root) is True
    assert skill_tools._is_within("/a/b/c/d", root) is True
    assert skill_tools._is_within("/a/b/cd", root) is False
    assert skill_tools._is_within("/a/b", root) is False


def test_resolve_skill_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_tools, "_skill_dirs", lambda: [str(tmp_path / "skills")])
    assert skill_tools._resolve_skill("../etc") is None
    assert skill_tools._resolve_skill("a/b") is None
    assert skill_tools._resolve_skill("") is None

@pytest.mark.parametrize(
    "env_key",
    [
        "HCAI_API_KEY",
        "INCEPTION_API_KEY",
        "OPENROUTER_API_KEY_FALLBACK",
        "GROQ_API_KEY",
    ],
)
def test_get_model_accepts_documented_provider_keys(monkeypatch, clean_env, env_key):
    """Setting any ONE of these documented env vars alone must make get_model()
    resolve to a real, usable model. The expected model is derived from the
    live providers.json (whichever it currently lists first for that
    provider) rather than pinned to a literal string, so adding/removing/
    reordering models never requires touching this test — only breaking the
    env-var -> provider wiring itself would."""
    from agent.provider_config import _get_models, _get_providers, _is_chat_model

    provider_id = next(p["id"] for p in _get_providers() if p.get("api_key_env_var_name") == env_key)
    expected = next(m["model"] for m in _get_models() if m["provider"] == provider_id and _is_chat_model(m))

    monkeypatch.setenv(env_key, "test-key")
    result = agent_mod.get_model()
    assert result.model_name == expected.split(":", 1)[-1]


def test_openrouter_models_only_use_hosts_that_dont_collect_data():
    from agent.provider_config import build_model

    model = build_model("openrouter:some/model:free", "k")
    assert model.model_name == "some/model:free"
    assert model.settings["openrouter_provider"]["data_collection"] == "deny"


# ---------------------------------------------------------------------------
# chat_postMessage / slack_api_call empty-params guard
# ---------------------------------------------------------------------------


def _run_ctx(client):
    from pydantic_ai import RunContext
    from types import SimpleNamespace

    deps = SimpleNamespace(
        client=client, channel_id="C1", thread_ts="1.2", user_id="U_TEST",
        last_screenshot_post_ts=0.0, sandbox_keepalive_seconds=0.0,
    )
    return RunContext(model=None, usage=None, prompt="", deps=deps)


def test_a_reminder_set_by_an_automated_turn_goes_to_whoever_started_it(monkeypatch):
    """An automated turn's user is "AUTOMATED": a reminder DM'd there can never arrive."""
    reminded = []
    monkeypatch.setattr("agent.tools.reminder_tool.schedule_reminder", lambda u, c, t, d: reminded.append(u) or "r1")
    ctx = _run_ctx(Mock())
    ctx.deps.user_id, ctx.deps.on_behalf_of = "AUTOMATED", "U0STARTER"
    agent_mod.schedule_reminder_tool(ctx, "check the build", 60)
    assert reminded == ["U0STARTER"]

    ctx.deps.on_behalf_of = ""
    assert agent_mod.schedule_reminder_tool(ctx, "check the build", 60).startswith("Error")
    assert reminded == ["U0STARTER"]


def test_chat_post_message_sends_as_bot():
    client = Mock()
    client.chat_postMessage.return_value = {"ok": True}
    result = agent_mod.chat_postMessage(_run_ctx(client), channel="U0B2VTYER33", text="hello")
    assert result == "Message sent."
    # U_TEST isn't a real Slack user id, so the post is credited as automated.
    client.chat_postMessage.assert_called_once_with(
        channel="U0B2VTYER33", markdown_text="hello\n\n(sent automatically by coolton)"
    )


def test_chat_post_message_includes_thread_ts_when_passed():
    client = Mock()
    client.chat_postMessage.return_value = {"ok": True}
    result = agent_mod.chat_postMessage(
        _run_ctx(client), channel="C1", text="hi", thread_ts="1.2"
    )
    assert result == "Message sent."
    client.chat_postMessage.assert_called_once_with(
        channel="C1", markdown_text="hi\n\n(sent automatically by coolton)", thread_ts="1.2",
    )


def test_chat_post_message_requires_channel_and_text():
    client = Mock()
    assert "channel is required" in agent_mod.chat_postMessage(_run_ctx(client), channel="", text="hi")
    assert "text is required" in agent_mod.chat_postMessage(_run_ctx(client), channel="C1", text="")
    client.chat_postMessage.assert_not_called()


def test_chat_post_message_reports_slack_error():
    client = Mock()
    client.chat_postMessage.return_value = {"ok": False, "error": "missing_argument"}
    result = agent_mod.chat_postMessage(_run_ctx(client), channel="C1", text="hi")
    assert "missing_argument" in result


def test_slack_api_call_rejects_chat_post_message_without_channel(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        result = agent_mod.slack_api_call(_run_ctx(Mock()), method="chat.postMessage", api_parameters="{}")
    assert "requires a 'channel'" in result
    post.assert_not_called()


def test_slack_api_call_rejects_chat_post_message_without_text(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        result = agent_mod.slack_api_call(
            _run_ctx(Mock()), method="chat.postMessage", api_parameters='{"channel": "C1"}'
        )
    assert "requires a 'text'" in result
    post.assert_not_called()


def test_slack_api_call_parses_json_string_parameters(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        result = agent_mod.slack_api_call(
            _run_ctx(Mock()), method="conversations.join", api_parameters='{"channel": "C0123456"}'
        )
    assert "Success" in result
    post.assert_called_once()
    assert post.call_args.kwargs["data"]["channel"] == "C0123456"


def test_slack_api_call_rejects_malformed_json_string(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        result = agent_mod.slack_api_call(
            _run_ctx(Mock()), method="conversations.join", api_parameters="{not valid json"
        )
    assert "must be valid JSON" in result
    post.assert_not_called()


def test_slack_api_call_rejects_a_json_array_as_parameters(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        result = agent_mod.slack_api_call(
            _run_ctx(Mock()), method="conversations.join", api_parameters='["C0123456"]'
        )
    assert "must be a JSON object" in result
    post.assert_not_called()


def test_slack_api_call_treats_blank_string_as_empty_parameters(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        result = agent_mod.slack_api_call(_run_ctx(Mock()), method="auth.test", api_parameters="")
    assert "Success" in result
    post.assert_called_once()


# ---------------------------------------------------------------------------
# create_slack_bot_tool / update_slack_bot_manifest_tool — manifest is now a
# JSON string too, for the same reason as slack_api_call's api_parameters.
# ---------------------------------------------------------------------------


def test_create_slack_bot_tool_parses_json_string_manifest(monkeypatch):
    seen = {}

    def fake_create_slack_bot(manifest, owner_id):
        seen["manifest"] = manifest
        return "Success: app created"

    monkeypatch.setattr("agent.tools.slack_bot_deploy.create_slack_bot", fake_create_slack_bot)
    result = slack_bots_tools.create_slack_bot_tool(
        _run_ctx(Mock()), manifest='{"display_information": {"name": "Test Bot"}}'
    )
    assert "Success" in result
    assert seen["manifest"] == {"display_information": {"name": "Test Bot"}}


def test_create_slack_bot_tool_rejects_malformed_json(monkeypatch):
    called = []
    monkeypatch.setattr(
        "agent.tools.slack_bot_deploy.create_slack_bot",
        lambda manifest: called.append(manifest) or "should not be called",
    )
    result = slack_bots_tools.create_slack_bot_tool(_run_ctx(Mock()), manifest="{not valid json")
    assert "must be valid JSON" in result
    assert called == []


def test_update_slack_bot_manifest_tool_parses_json_string_manifest(monkeypatch):
    seen = {}

    def fake_update(uuid, manifest, requester_id, admin=None):
        seen["uuid"] = uuid
        seen["manifest"] = manifest
        return "Manifest updated for app A123."

    monkeypatch.setattr("agent.tools.slack_bot_deploy.update_slack_bot_manifest", fake_update)
    result = slack_bots_tools.update_slack_bot_manifest_tool(
        _run_ctx(Mock()), uuid="A123", manifest='{"display_information": {"name": "Test Bot"}}'
    )
    assert "Manifest updated" in result
    assert seen["uuid"] == "A123"
    assert seen["manifest"] == {"display_information": {"name": "Test Bot"}}


def test_update_slack_bot_manifest_tool_rejects_a_json_array(monkeypatch):
    called = []
    monkeypatch.setattr(
        "agent.tools.slack_bot_deploy.update_slack_bot_manifest",
        lambda uuid, manifest: called.append(manifest) or "should not be called",
    )
    result = slack_bots_tools.update_slack_bot_manifest_tool(_run_ctx(Mock()), uuid="A123", manifest="[1, 2]")
    assert "must be a JSON object" in result
    assert called == []


def test_slack_api_call_allows_empty_params_for_other_methods(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        result = agent_mod.slack_api_call(_run_ctx(Mock()), method="auth.test", api_parameters="{}")
    assert "Success" in result
    post.assert_called_once()


def test_slack_api_call_returns_full_error_json(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {
            "ok": False,
            "error": "missing_argument",
            "required": "user",
            "provided": ["token"],
        }
        result = agent_mod.slack_api_call(
            _run_ctx(Mock()), method="users.info", api_parameters="{}"
        )
    assert "missing_argument" in result
    assert "required" in result
    assert "user" in result
    assert "provided" in result


def test_slack_api_call_as_bot_rejects_chat_post_message_without_channel(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    with patch("agent.tools.slack_bot_api.requests.post") as post:
        result = agent_mod.slack_api_call_as_bot_tool(_run_ctx(Mock()), method="chat.postMessage", api_parameters="{}")
    assert "requires a 'channel'" in result
    post.assert_not_called()


# ---------------------------------------------------------------------------
# _run_with_provider_chain — live model display in the plan block
# ---------------------------------------------------------------------------


def test_run_with_provider_chain_shows_model_before_run_sync_returns(monkeypatch, clean_env):
    """The plan block used to only learn which model answered after the whole
    turn (including every tool call) finished. It must now show the model as
    soon as an attempt starts, i.e. before run_sync is even called."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"})],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)

    call_order = []
    monkeypatch.setattr(
        "agent.plan_block.set_model_task",
        lambda deps, model_used, status="in_progress": call_order.append(("set_model_task", model_used)),
    )

    def fake_run_sync(**kwargs):
        call_order.append(("run_sync", None))
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    result, provider = agent_mod._run_with_provider_chain(fake_agent, {}, deps)

    assert provider == "anthropic"
    assert call_order == [
        ("set_model_task", "anthropic / anthropic:claude-sonnet-4-6"),
        ("run_sync", None),
    ]
    assert deps.model_used == "anthropic / anthropic:claude-sonnet-4-6"


def test_run_with_provider_chain_updates_model_task_again_on_fallback(monkeypatch, clean_env, unbuilt_models):
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [
            ("hcai_0", {"model": "openai/gpt-5.6-luna", "api_key": "k"}),
            ("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"}),
        ],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.fallback_cache.mark_dead", lambda name, err: None)

    shown_models = []
    monkeypatch.setattr(
        "agent.plan_block.set_model_task",
        lambda deps, model_used, status="in_progress": shown_models.append(model_used),
    )

    calls = {"n": 0}

    def fake_run_sync(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("401 unauthorized")  # hard error, no retry, falls to next provider
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    result, provider = agent_mod._run_with_provider_chain(fake_agent, {}, deps)

    assert provider == "anthropic"
    assert shown_models == ["hcai_0 / openai/gpt-5.6-luna", "anthropic / anthropic:claude-sonnet-4-6"]


@pytest.mark.parametrize("error", [
    "Error code: 429 - Daily spending limit of $3 reached. Need a higher limit? hey@mahadk.com",
    'status_code: 429, body: The request would exceed the "OpenRouter top-up wait" spending limit',
    "status_code: 402, body: Insufficient credits",
    "status_code: 403, body: You are banned from using this service.",
])
def test_run_with_provider_chain_skips_entire_family_on_daily_spending_limit(monkeypatch, clean_env, error, unbuilt_models):
    """HCAI's daily spending cap fails EVERY model routed through its one
    shared account with a 429 — and "429" is in retryable_errors, so before
    this check existed the same dead model got retried with exponential
    backoff (up to its configured max_retries), and then the NEXT hcai_*
    model repeated that same slow, guaranteed-to-fail cycle. This must
    instead mark the whole family dead immediately, skip past every other
    hcai_* entry with no further attempt, and fall straight through to the
    next real provider."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [
            ("hcai_0", {"model": "openai/gpt-5.6-luna", "api_key": "k", "max_retries": 5}),
            ("hcai_1", {"model": "z-ai/glm-5.3-flash", "api_key": "k", "max_retries": 5}),
            ("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"}),
        ],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.fallback_cache.get_dead_families", lambda: {})
    marked = []
    monkeypatch.setattr("agent.fallback_cache.mark_family_dead", lambda family, reason: marked.append(family))
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)
    slept = []
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: slept.append(s))

    attempted = []

    def fake_run_sync(**kwargs):
        attempted.append(kwargs.get("model"))
        if len(attempted) == 1:
            raise ModelHTTPError(429, "m", body=error)
        return SimpleNamespace(output="ok")

    warned = []
    monkeypatch.setattr("agent.hcai_status.warn_hcai_outage", lambda deps, reason: warned.append(deps))
    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    result, provider = agent_mod._run_with_provider_chain(fake_agent, {}, deps)

    assert provider == "anthropic"
    # hcai_0 attempted once and failed; hcai_1 never attempted at all (skipped
    # in-loop once the family was marked dead); anthropic then succeeds.
    assert len(attempted) == 2
    assert marked == ["hcai"]
    assert slept == []  # no exponential-backoff retry against a guaranteed-dead model
    assert warned == [deps]  # the thread is told coolton's HCAI credits ran out


def test_a_tool_error_that_reads_like_an_outage_marks_nothing(monkeypatch, clean_env, unbuilt_models):
    """A tool's exception can carry text anyone wrote (a fetched page, a message): only
    the provider's own errors may mark a key or a whole provider family out."""
    from types import SimpleNamespace

    monkeypatch.setattr(agent_mod, "_resolve_provider_order", lambda user_id, tag=None, **kw: [
        ("hcai_0", {"model": "m0", "api_key": "k"}), ("anthropic", {"model": "anthropic:x", "api_key": "k"})])
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    calls = []

    def fake_run_sync(**kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Daily spending limit of $3 reached. Payment required.")
        return SimpleNamespace(output="ok")

    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)
    agent_mod._run_with_provider_chain(SimpleNamespace(run_sync=fake_run_sync), {}, deps)

    from agent import fallback_cache
    assert fallback_cache.get_dead_families() == {} and fallback_cache.get_out_keys() == {}


@pytest.mark.parametrize("status, body", [
    (429, "Daily spending limit of $3 reached. Need a higher limit? hey@mahadk.com"),
    # Seen live: a key's limit answered with a 402, which used to mark all of HCAI dead.
    (402, '{"error":"Spending limit reached. Need a higher limit? hey@mahadk.com"}'),
])
def test_run_with_provider_chain_switches_hcai_to_its_next_key_when_one_runs_out(monkeypatch, clean_env, isolated_config,
                                                                                 status, body):
    """One HCAI key's account hitting its spending limit isn't HCAI being out: every
    HCAI model carries on with the next key, and nothing is marked dead or warned."""
    from types import SimpleNamespace

    isolated_config({
        "providers": [{"id": "hcai", "api_url": "https://x.invalid/v1", "api_key_env_var_name": "K1",
                       "fallback_api_key_env_var_names": ["K2"]}],
        "models": [{"provider": "hcai", "model": "m0"}, {"provider": "hcai", "model": "m1"}],
    })
    monkeypatch.setenv("K1", "key-one")
    monkeypatch.setenv("K2", "key-two")
    order = [("hcai_0", {"model": "m0", "api_key": "key-one", "base_url": "https://x.invalid/v1"}),
             ("hcai_1", {"model": "m1", "api_key": "key-one", "base_url": "https://x.invalid/v1"})]
    monkeypatch.setattr(agent_mod, "_resolve_provider_order", lambda user_id, tag=None, **kw: order)
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda s: None)
    warned = []
    monkeypatch.setattr("agent.hcai_status.warn_hcai_outage", lambda deps, reason: warned.append(reason))
    keys = []

    def fake_run_sync(**kwargs):
        keys.append(kwargs["model"]._provider.client.api_key)
        if keys[-1] == "key-one":
            raise ModelHTTPError(status, "m0", body=body)
        return SimpleNamespace(output="ok")

    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)
    _, provider = agent_mod._run_with_provider_chain(SimpleNamespace(run_sync=fake_run_sync), {}, deps)

    from agent import fallback_cache, provider_config
    assert (provider, keys) == ("hcai_0", ["key-one", "key-two"])
    assert order[1][1]["api_key"] == "key-two"  # the family's other models switch too
    assert set(fallback_cache.get_out_keys()) == {"K1"} and fallback_cache.get_dead_families() == {}
    assert provider_config.provider_api_key(provider_config._provider_map()["hcai"]) == "key-two"
    assert warned == []


def test_run_with_provider_chain_forces_single_tool_call_for_minimax(monkeypatch, clean_env, unbuilt_models):
    """MiniMax models served via OpenAI-compatible gateways (kilocode, OpenRouter) have
    been observed live leaking a broken multi-tool-call attempt as raw text instead of
    proper structured tool_calls when asked for more than one tool in a turn (see
    agent.plan_block._looks_like_tool_call_leakage). Forcing parallel_tool_calls=False
    for these models specifically avoids the batching path that triggers it, without
    changing behavior for any other provider."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [("kilocode_0", {"model": "minimax/minimax-m3:free", "api_key": "k"})],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    seen_settings = []

    def fake_run_sync(**kwargs):
        seen_settings.append(kwargs.get("model_settings"))
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    agent_mod._run_with_provider_chain(fake_agent, {"model_settings": {"temperature": 0.5}}, deps)

    assert seen_settings == [{"temperature": 0.5, "parallel_tool_calls": False}]


def test_claude_through_an_openai_compatible_gateway_asks_to_be_prompt_cached(monkeypatch, clean_env, unbuilt_models):
    """Seen live: every Claude Haiku 5.5 request through HCAI (OpenRouter) reported
    cache_read 0, paying full price for its ~60k-token prefix on every call. OpenRouter
    only caches a Claude model when the request carries a cache_control marker."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [("hcai_0", {"model": "anthropic/claude-haiku-5.5", "api_key": "k"})],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)
    seen_settings = []
    fake_agent = SimpleNamespace(run_sync=lambda **kw: seen_settings.append(kw.get("model_settings")) or SimpleNamespace(output="ok"))
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    agent_mod._run_with_provider_chain(fake_agent, {"model_settings": {"temperature": 0.5}}, deps)

    assert seen_settings == [{"temperature": 0.5, "extra_body": {"cache_control": {"type": "ephemeral"}}}]


def test_run_with_provider_chain_leaves_other_models_settings_untouched(monkeypatch, clean_env):
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"})],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    seen_settings = []

    def fake_run_sync(**kwargs):
        seen_settings.append(kwargs.get("model_settings"))
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)

    agent_mod._run_with_provider_chain(fake_agent, {"model_settings": {"temperature": 0.5}}, deps)

    assert seen_settings == [{"temperature": 0.5}]


def test_run_with_provider_chain_resumes_from_checkpoint_after_mid_turn_fallback(monkeypatch, clean_env, unbuilt_models):
    """If a provider fails AFTER real tool calls already ran this turn (agent.plan_block's
    before_tool_execute hook checkpoints progress into deps.last_attempt_messages on every
    call), the next fallback attempt must resume from that checkpoint instead of silently
    restarting the turn from its original pre-tool-call history — otherwise the fallback
    model has no memory of what already happened and the turn looks like it "reset"."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [
            ("hcai_0", {"model": "openai/gpt-5.6-luna", "api_key": "k"}),
            ("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"}),
        ],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.fallback_cache.mark_dead", lambda name, err: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    checkpoint = ["fake-partial-history-after-a-tool-call"]
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None)
    seen_kwargs = []

    def fake_run_sync(**kwargs):
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            # Simulate the hook having fired for a tool call this attempt already made
            # before the model then failed on its next completion.
            deps.last_attempt_messages = checkpoint
            raise RuntimeError("401 unauthorized")  # hard error, falls to next provider
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    run_kwargs = {"user_prompt": "original prompt", "message_history": ["original history"]}

    result, provider = agent_mod._run_with_provider_chain(fake_agent, run_kwargs, deps)

    assert provider == "anthropic"
    assert len(seen_kwargs) == 2
    assert seen_kwargs[0]["message_history"] == ["original history"]
    assert seen_kwargs[0]["user_prompt"] == "original prompt"
    # The fallback attempt resumes from the checkpoint, not the turn's original history.
    assert seen_kwargs[1]["message_history"] is checkpoint
    assert seen_kwargs[1]["user_prompt"] is None


def test_run_with_provider_chain_does_not_touch_history_without_progress(monkeypatch, clean_env, unbuilt_models):
    """No tool call ran before the failure (deps.last_attempt_messages never got
    reassigned, e.g. an immediate auth error, or a subagent/kevinton caller that never
    wires up the hook at all) — the next attempt must use the original run_kwargs
    unchanged, not silently swap in an unrelated/stale checkpoint."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [
            ("hcai_0", {"model": "openai/gpt-5.6-luna", "api_key": "k"}),
            ("anthropic", {"model": "anthropic:claude-sonnet-4-6", "api_key": "k"}),
        ],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.fallback_cache.mark_dead", lambda name, err: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    # A stale checkpoint left over from something unrelated (e.g. a prior subagent call
    # sharing this same deps) must never leak into this attempt's fallback.
    stale_checkpoint = ["stale, unrelated history"]
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=stale_checkpoint)
    seen_kwargs = []

    def fake_run_sync(**kwargs):
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            raise RuntimeError("401 unauthorized")
        return SimpleNamespace(output="ok")

    fake_agent = SimpleNamespace(run_sync=fake_run_sync)
    run_kwargs = {"user_prompt": "original prompt", "message_history": ["original history"]}

    result, provider = agent_mod._run_with_provider_chain(fake_agent, run_kwargs, deps)

    assert provider == "anthropic"
    assert seen_kwargs[1]["message_history"] == ["original history"]
    assert seen_kwargs[1]["user_prompt"] == "original prompt"


def test_run_with_provider_chain_includes_raw_http_body_in_all_errors(monkeypatch, clean_env):
    """A pydantic ValidationError on the response (e.g. "3 validation errors for
    ChatCompletion ... input_value=None") only says the SDK couldn't parse a
    ChatCompletion out of it — not what the base_url provider actually sent back.
    Same raw-body capture as provider_probe.test_provider, now wired into the real
    turn path too (observed live: HCAI/OpenRouter disguising a 429 as HTTP 200 with
    an error payload instead of a real ChatCompletion)."""
    import httpx
    from pydantic_ai import Agent

    monkeypatch.setenv("HCAI_API_KEY", "k")
    monkeypatch.setattr(
        agent_mod, "_resolve_provider_order",
        lambda user_id, tag=None, **kw: [
            ("hcai_0", {"model": "openai/gpt-5.6-luna", "api_key": "k", "base_url": "https://fake.example/v1"}),
        ],
    )
    monkeypatch.setattr("agent.fallback_cache.set_working_provider", lambda name: None)
    monkeypatch.setattr("agent.fallback_cache.mark_dead", lambda name, err: None)
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    def handler(request):
        return httpx.Response(
            200,
            json={"id": "gen-fake", "error": {"message": "temporarily rate-limited upstream", "code": 429}},
        )

    real_init = httpx.AsyncClient.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)

    from types import SimpleNamespace
    deps = SimpleNamespace(user_id=None, provider_tag_filter=None, plan_ts=None, last_attempt_messages=None)
    real_agent = Agent(deps_type=type(deps), system_prompt="test")
    run_kwargs = {"user_prompt": "hi", "message_history": None}

    with pytest.raises(RuntimeError) as exc_info:
        agent_mod._run_with_provider_chain(real_agent, run_kwargs, deps)

    message = str(exc_info.value)
    assert "raw HTTP 200 body" in message
    assert "temporarily rate-limited upstream" in message


# ---------------------------------------------------------------------------
# Embeds (whiteboard, HTML, computer_stream_tool) must reply in the current
# thread, not post a new top-level message — send_web_embed's payload had no
# thread_ts at all until now.
# ---------------------------------------------------------------------------


def test_send_web_embed_sends_thread_ts_only_when_given(monkeypatch):
    """Without a thread it must not send an empty thread_ts, which Slack rejects."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        agent_mod.send_web_embed(channel_id="C1", text="t", url="https://example.com", title="title", thread_ts="1.2")
        assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"
        agent_mod.send_web_embed(channel_id="C1", text="t", url="https://example.com", title="title")
        assert "thread_ts" not in post.call_args.kwargs["json"]


def test_send_whiteboard_embed_rejects_a_malformed_whiteboard_id():
    """whiteboard_id is model-supplied and gets interpolated straight into a
    URL path an embed's iframe src carries to the frontend — anything other
    than the documented 6-hex-digit id (e.g. a path-traversal or
    query-string payload) must be replaced with a fresh random id instead of
    used verbatim."""
    url, _, _, whiteboard_id = agent_mod.send_whiteboard_embed(whiteboard_id="../evil?x=1")
    assert "../evil" not in url
    assert agent_mod._WHITEBOARD_ID_RE.match(whiteboard_id)


def test_send_whiteboard_embed_accepts_a_valid_hex_id():
    url, _, _, whiteboard_id = agent_mod.send_whiteboard_embed(whiteboard_id="3A9F01")
    assert whiteboard_id == "3A9F01"
    assert url == "https://whiteboard.felix.hackclub.app/3A9F01"


def test_whiteboard_embed_tool_threads_off_the_current_deps_thread_ts(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        agent_mod.send_whiteboard_embed_tool(_run_ctx(Mock()))
    assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"  # _run_ctx's deps.thread_ts


def test_html_embed_tool_threads_off_the_current_deps_thread_ts(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.web64_client.upload_bytes", lambda *a, **k: "https://example.com/e.html")
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        agent_mod.send_html_embed_tool(_run_ctx(Mock()), html="<p>hi</p>")
    assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"


def test_agent_browser_stream_tool_posts_into_the_thread_and_keeps_the_sandbox_warm(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(
        agent_mod, "_agent_browser_stream_start",
        lambda channel_id, thread_ts: "https://x.e2b.app/vnc.html",
    )
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))
    ctx = _run_ctx(Mock())
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        result = agent_mod.agent_browser_stream_tool(ctx)
    assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"
    assert post.call_args.kwargs["json"]["blocks"][0]["video_url"] == "https://x.e2b.app/vnc.html"
    assert ctx.deps.sandbox_keepalive_seconds == 120
    assert armed == [("C1", "1.2", 120)]
    # send_web_embed's return value is always a non-empty string (success or
    # error), and computer_stream_tool's identical `if error:` check treats any
    # of them as the failure branch — matching that existing (if surprising)
    # behavior rather than diverging from it for just this tool.
    assert result == "Success: Embed sent to C1 | url: https://x.e2b.app/vnc.html"


def test_agent_browser_stream_tool_requires_e2b_api_key(monkeypatch):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    ctx = _run_ctx(Mock())
    result = agent_mod.agent_browser_stream_tool(ctx)
    assert "E2B_API_KEY" in result


# ---------------------------------------------------------------------------
# run_linux_command runs the command as a job (agent.tools.sandbox_background): it waits
# up to `timeout` seconds (max 5 minutes), never kills for time, and a command still
# running is registered as a background job instead.
# ---------------------------------------------------------------------------


def _job_reply(script, status="DONE", code=0, out="ok", err=""):
    """What the sandbox prints for one of run_and_wait's scripts (its random marker included)."""
    import re
    from types import SimpleNamespace

    m = re.search(r"^m=(COOLTON_JOB_[0-9a-f]+)$", script, re.M).group(1)
    lines = [f"{m} STATUS {status} {code if status == 'DONE' else ''}"]
    if status == "DONE":
        lines.append(f"{m} SIZES {len(out)} {len(err)}")
    lines += [f"{m} STDOUT", out, "", f"{m} STDERR", err, "", f"{m} END"]
    return SimpleNamespace(stdout="\n".join(lines) + "\n", stderr="", exit_code=0)


def _fake_sandbox_recording_timeout(monkeypatch, **reply):
    from types import SimpleNamespace

    class _FakeCommands:
        calls = []

        def run(self, cmd, envs=None, timeout=None):
            _FakeCommands.last_call = {"cmd": cmd, "envs": envs, "timeout": timeout}
            _FakeCommands.calls.append(cmd)
            if "m=COOLTON_JOB_" in cmd:
                return _job_reply(cmd, **reply)
            return SimpleNamespace(stdout="4242", stderr="", exit_code=0)  # e.g. reading the pid

    class _FakeSandbox:
        def __init__(self):
            self.commands = _FakeCommands()
            self.paused = 0

        def pause(self):
            self.paused += 1

    _FakeCommands.calls = []
    fake_sandbox = _FakeSandbox()
    monkeypatch.setattr(agent_mod, "get_or_create_sandbox", lambda c, t: (fake_sandbox, None))
    return _FakeCommands, fake_sandbox


def test_run_linux_command_waits_up_to_5_minutes_by_default(monkeypatch):
    from agent.tools import sandbox_background

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    seen = {}
    monkeypatch.setattr(agent_mod, "get_or_create_sandbox", lambda c, t: (Mock(), None))
    monkeypatch.setattr(sandbox_background, "run_and_wait",
                        lambda sb, cmd, wait, **kw: seen.update(wait=wait, pty=kw.get("pty")) or ("done", None))
    ctx = _run_ctx(Mock())
    agent_mod.run_linux_command(ctx, "echo hi")
    assert seen == {"wait": 300, "pty": False}
    for given, expected in ((0, 300), (30, 30), (999999, 300), (-5, 1)):
        agent_mod.run_linux_command(ctx, "echo hi", timeout=given)
        assert seen["wait"] == expected


def test_run_linux_command_reports_a_finished_command_like_a_plain_one(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    _fake_sandbox_recording_timeout(monkeypatch, code=1, out="test output", err="boom")
    result = agent_mod.run_linux_command(_run_ctx(Mock()), "make test")
    assert result == "STDOUT:\ntest output\n\nSTDERR:\nboom\n\nExit Code: 1"


def test_run_linux_command_backgrounds_a_command_still_running(monkeypatch):
    from agent import background_jobs_store

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    registered, started = [], []
    monkeypatch.setattr(background_jobs_store, "register_job",
                        lambda *a, started_at=None: (registered.append(a), started.append(started_at)))
    monkeypatch.setattr(background_jobs_store, "has_pending_jobs", lambda c, t: bool(registered))
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: None)
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "keep_warm", lambda *a: None)
    fake_commands, fake_sandbox = _fake_sandbox_recording_timeout(monkeypatch, status="RUNNING", out="step 1")

    from agent.tools import sandbox_background

    entered = []
    real_run_and_wait = sandbox_background.run_and_wait
    monkeypatch.setattr(sandbox_background, "run_and_wait",
                        lambda *a, **k: (entered.append(time.time()), real_run_and_wait(*a, **k))[1])
    result = agent_mod.run_linux_command(_run_ctx(Mock()), "make build", timeout=5)

    assert "now running in the background" in result and "PID 4242" in result
    assert "/home/user/.coolton/jobs/" in result and "stdin" in result and "step 1" in result
    assert registered and registered[0][4] == "make build"
    # Its start, not when it was handed to the background (what !status shows as its age).
    assert started[0] is not None and started[0] <= entered[0]
    assert fake_sandbox.paused == 0  # a paused sandbox would freeze the job


def test_run_linux_command_hands_back_a_command_waiting_for_input(monkeypatch):
    from agent import background_jobs_store

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(background_jobs_store, "register_job", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: None)
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "keep_warm", lambda *a: None)
    _fake_sandbox_recording_timeout(monkeypatch, status="INPUT", out="Continue? [y/N]")
    result = agent_mod.run_linux_command(_run_ctx(Mock()), "apt-get install foo")
    assert "waiting for input" in result and "Continue? [y/N]" in result and "background_command_input_tool" in result


def test_run_linux_command_kills_the_job_when_the_run_is_stopped(monkeypatch):
    from agent import stop_store

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_commands, _ = _fake_sandbox_recording_timeout(monkeypatch, status="RUNNING")
    monkeypatch.setattr(stop_store, "stop_requested_for", lambda *a: True)
    result = agent_mod.run_linux_command(_run_ctx(Mock()), "sleep 1000")
    assert result.startswith("Stopped")
    assert any("kill -- -" in c for c in fake_commands.calls)


# ---------------------------------------------------------------------------
# Sandbox keepalive (agent.sandbox_keepalive) — a VNC stream needs the sandbox
# to survive between commands, not pause the instant each one returns.
# ---------------------------------------------------------------------------


def test_run_linux_command_pauses_immediately_when_keepalive_is_off(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_commands, fake_sandbox = _fake_sandbox_recording_timeout(monkeypatch)
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))
    ctx = _run_ctx(Mock())
    ctx.deps.sandbox_keepalive_seconds = 0.0
    agent_mod.run_linux_command(ctx, "echo hi")
    assert fake_sandbox.paused == 1
    assert armed == []


def test_run_linux_command_arms_keepalive_instead_of_pausing_when_active(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_commands, fake_sandbox = _fake_sandbox_recording_timeout(monkeypatch)
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))
    ctx = _run_ctx(Mock())
    ctx.deps.sandbox_keepalive_seconds = 120
    agent_mod.run_linux_command(ctx, "echo hi")
    assert fake_sandbox.paused == 0
    assert armed == [("C1", "1.2", 120)]


def test_run_linux_command_stays_warm_for_a_pending_background_job(monkeypatch):
    """No VNC stream requested this turn (sandbox_keepalive_seconds == 0), but a
    background job is pending on this thread — must still arm, not pause, and
    for at least BG_JOB_KEEPALIVE_SECONDS so the job keeps making progress."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_commands, fake_sandbox = _fake_sandbox_recording_timeout(monkeypatch)
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "keep_warm", lambda *a: armed.append(a))
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda c, t: True)
    ctx = _run_ctx(Mock())
    ctx.deps.sandbox_keepalive_seconds = 0.0
    agent_mod.run_linux_command(ctx, "echo hi")
    assert fake_sandbox.paused == 0
    from agent.tools.sandbox_background import BG_JOB_KEEPALIVE_SECONDS
    assert armed == [("C1", "1.2", BG_JOB_KEEPALIVE_SECONDS)]


def test_should_force_pause_sandbox_true_with_no_pending_jobs(monkeypatch):
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda c, t: False)
    assert agent_mod._should_force_pause_sandbox("C1", "1.1") is True


def test_should_force_pause_sandbox_false_with_a_pending_job(monkeypatch):
    """The whole point of backgrounding a command is that it keeps running past
    the turn that started it — run_agent's end-of-turn cleanup must not force-
    pause the sandbox out from under it just because the turn ended."""
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda c, t: True)
    assert agent_mod._should_force_pause_sandbox("C1", "1.1") is False


# ---------------------------------------------------------------------------
# Sandbox file/background tool wrappers — each just forwards ctx.deps.channel_id/
# thread_ts and its own args to the plain function in agent.tools.sandbox_files /
# agent.tools.sandbox_background (see tests/test_sandbox_files.py and
# tests/test_sandbox_background.py for the actual behavior of those functions).
# ---------------------------------------------------------------------------


def _capturing(captured, retval):
    """A stand-in for a monkeypatched function: records the args it was
    called with under captured["args"] and always returns `retval`
    (unlike `lambda *a: captured.setdefault(...) or retval`, which breaks the
    moment `a` itself is truthy — setdefault returns the stored value, so a
    non-empty args tuple short-circuits the `or` and `retval` never wins)."""
    def _fn(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return retval
    return _fn


def test_read_sandbox_file_tool_forwards_offset_and_limit(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_files.read_sandbox_file", _capturing(captured, "file contents"))
    ctx = _run_ctx(Mock())
    result = agent_mod.read_sandbox_file_tool(ctx, "/f.txt", offset=5, limit=10)
    assert result == "file contents"
    assert captured["args"] == ("C1", "1.2", "/f.txt", 5, 10)


def test_write_sandbox_file_tool_forwards_path_and_content(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_files.write_sandbox_file", _capturing(captured, "ok"))
    ctx = _run_ctx(Mock())
    agent_mod.write_sandbox_file_tool(ctx, "/f.txt", "hello")
    assert captured["args"] == ("C1", "1.2", "/f.txt", "hello")


def test_edit_sandbox_file_tool_forwards_all_args(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_files.edit_sandbox_file", _capturing(captured, "ok"))
    ctx = _run_ctx(Mock())
    agent_mod.edit_sandbox_file_tool(ctx, "/f.py", "old", "new", replace_all=True)
    assert captured["args"] == ("C1", "1.2", "/f.py", "old", "new", True)


def test_search_sandbox_files_tool_forwards_all_args(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_files.search_sandbox_files", _capturing(captured, "matches"))
    ctx = _run_ctx(Mock())
    agent_mod.search_sandbox_files_tool(
        ctx, "pattern", path="/repo", glob="*.py", case_insensitive=True,
        output_mode="count", context_lines=2, head_limit=10,
    )
    assert captured["args"] == ("C1", "1.2", "pattern", "/repo", "*.py", True, "count", 2, 10)


def test_list_sandbox_files_tool_forwards_all_args(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_files.list_sandbox_files", _capturing(captured, "files"))
    ctx = _run_ctx(Mock())
    agent_mod.list_sandbox_files_tool(ctx, "**/*.py", path="/repo", limit=5)
    assert captured["args"] == ("C1", "1.2", "**/*.py", "/repo", 5)


def test_run_background_command_tool_forwards_command_user_and_cwd(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_background.run_background_command", _capturing(captured, "started"))
    ctx = _run_ctx(Mock())
    agent_mod.run_background_command_tool(ctx, "npm run dev", cwd="/app")
    assert captured["args"] == ("C1", "1.2", "npm run dev", "U_TEST", "/app")
    assert captured["kwargs"] == {"pty": False}


# ---------------------------------------------------------------------------
# skip(preserve=...) — plain skip() discards the turn (pre-turn history,
# deleted plan block, matching "called as skip's documented VERY FIRST tool").
# preserve=True means real work happened first and must survive.
# ---------------------------------------------------------------------------


def test_skip_default_does_not_preserve_history(monkeypatch):
    ctx = _run_ctx(Mock())
    ctx.deps.halted_messages = None
    ctx.deps.last_attempt_messages = ["should not be used"]
    with pytest.raises(agent_mod.HaltRun):
        agent_mod.skip(ctx)
    assert ctx.deps.should_skip is True
    assert ctx.deps.skip_preserve is False
    assert ctx.deps.halted_messages is None


def test_skip_preserve_true_snapshots_last_attempt_messages(monkeypatch):
    ctx = _run_ctx(Mock())
    ctx.deps.halted_messages = None
    ctx.deps.last_attempt_messages = ["msg1", "tool-result-2"]
    with pytest.raises(agent_mod.HaltRun):
        agent_mod.skip(ctx, preserve=True)
    assert ctx.deps.should_skip is True
    assert ctx.deps.skip_preserve is True
    assert ctx.deps.halted_messages == ["msg1", "tool-result-2"]


# ---------------------------------------------------------------------------
# wait_tool — a one-off pause/resume, ends the turn the same way skip(preserve=True)
# does on success, but returns a plain error string (no HaltRun) on failure.
# ---------------------------------------------------------------------------


def test_code_mode_cant_call_tools_that_end_the_turn_or_need_a_thread():
    """wait_tool and skip end the whole top-level turn by raising HaltRun, and a code
    channel needs the Slack thread itself: none of that makes sense from inside a
    code_mode sandboxed loop."""
    allowlist, signatures = agent_mod._code_mode_tools()
    for tool in ("wait_tool", "skip", "create_code_channel_tool", "code_mode", "run_linux_command"):
        assert tool in agent_mod.agent._function_toolset.tools
        assert tool not in allowlist
        assert tool not in signatures
    assert "fetch_url_tool" in allowlist


def test_wait_tool_ends_the_turn_like_skip_preserve_on_success(monkeypatch):
    ctx = _run_ctx(Mock())
    ctx.deps.halted_messages = None
    ctx.deps.last_attempt_messages = ["msg1"]
    monkeypatch.setattr("agent.scheduler.create_wait", lambda *a: "abcd1234")

    with pytest.raises(agent_mod.HaltRun):
        agent_mod.wait_tool(ctx, 60, "the build to finish")

    assert ctx.deps.should_skip is True
    assert ctx.deps.skip_preserve is True
    assert ctx.deps.halted_messages == ["msg1"]


def test_wait_tool_forwards_deps_to_create_wait(monkeypatch):
    ctx = _run_ctx(Mock())
    ctx.deps.halted_messages = None
    ctx.deps.last_attempt_messages = None
    captured = {}
    monkeypatch.setattr(
        "agent.scheduler.create_wait",
        lambda user_id, channel_id, thread_ts, reason, seconds: captured.update(
            user_id=user_id, channel_id=channel_id, thread_ts=thread_ts, reason=reason, seconds=seconds
        ) or "abcd1234",
    )
    with pytest.raises(agent_mod.HaltRun):
        agent_mod.wait_tool(ctx, 90, "the deploy")
    assert captured == {
        "user_id": "U_TEST", "channel_id": "C1", "thread_ts": "1.2", "reason": "the deploy", "seconds": 90,
    }


def test_a_woken_turns_waits_and_tasks_belong_to_the_person_not_automated(monkeypatch, tmp_path):
    """A turn woken after a wait runs as "AUTOMATED": what it creates must still be the
    person's, or it escapes their budget and ban, and every woken turn could manage it."""
    from agent import scheduler

    monkeypatch.setattr(scheduler, "SCHEDULED_TASKS_FILE", str(tmp_path / "tasks.json"))
    ctx = _run_ctx(Mock())
    ctx.deps.user_id, ctx.deps.on_behalf_of = "AUTOMATED", "U_PERSON"
    ctx.deps.halted_messages = ctx.deps.last_attempt_messages = None
    waits = []
    monkeypatch.setattr("agent.scheduler.create_wait", lambda user_id, *a: waits.append(user_id) or "w1")
    with pytest.raises(agent_mod.HaltRun):
        agent_mod.wait_tool(ctx, 30, "again")
    assert waits == ["U_PERSON"]

    agent_mod.create_scheduled_task_tool(ctx, "check the build", "0 * * * *", timezone="UTC")
    assert [t["user_id"] for t in scheduler._load_tasks()["tasks"]] == ["U_PERSON"]
    other = _run_ctx(Mock())
    other.deps.user_id, other.deps.on_behalf_of = "AUTOMATED", "U_SOMEONE_ELSE"
    assert "No scheduled tasks" in agent_mod.list_scheduled_tasks_tool(other)


def test_wait_tool_returns_the_error_without_halting_the_turn(monkeypatch):
    ctx = _run_ctx(Mock())
    monkeypatch.setattr("agent.scheduler.create_wait", lambda *a: "Error: seconds must be positive.")

    result = agent_mod.wait_tool(ctx, 0, "reason")

    assert result == "Error: seconds must be positive."
    assert not hasattr(ctx.deps, "should_skip") or ctx.deps.should_skip is not True


# ---------------------------------------------------------------------------
# submit_feedback_tool / upload_emoji_tool — thin delegating wrappers
# ---------------------------------------------------------------------------


def test_submit_feedback_tool_forwards_deps(monkeypatch):
    ctx = _run_ctx(Mock())
    captured = {}
    monkeypatch.setattr(
        "agent.tools.feedback.submit_feedback",
        lambda user_id, channel_id, kind, body: captured.update(
            user_id=user_id, channel_id=channel_id, kind=kind, body=body
        ) or "Logged bug feedback. Thanks!",
    )
    result = agent_mod.submit_feedback_tool(ctx, "bug", "it broke")
    assert result == "Logged bug feedback. Thanks!"
    assert captured == {"user_id": "U_TEST", "channel_id": "C1", "kind": "bug", "body": "it broke"}


def test_upload_emoji_tool_forwards_deps(monkeypatch):
    ctx = _run_ctx(Mock())
    captured = {}
    monkeypatch.setattr(
        "agent.tools.slack_emoji.upload_emoji",
        lambda channel_id, thread_ts, name, path, alias_for: captured.update(
            channel_id=channel_id, thread_ts=thread_ts, name=name, path=path, alias_for=alias_for
        ) or "Added :party:.",
    )
    result = agent_mod.upload_emoji_tool(ctx, "party", path="/home/user/party.png")
    assert result == "Added :party:."
    assert captured == {
        "channel_id": "C1", "thread_ts": "1.2", "name": "party", "path": "/home/user/party.png", "alias_for": "",
    }


def test_check_background_command_tool_forwards_job_id_and_tail_lines(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_background.check_background_command", _capturing(captured, "status"))
    ctx = _run_ctx(Mock())
    agent_mod.check_background_command_tool(ctx, "abcd1234", tail_lines=50)
    assert captured["args"] == ("C1", "1.2", "abcd1234", 50)


def test_kill_background_command_tool_forwards_job_id(monkeypatch):
    captured = {}
    monkeypatch.setattr("agent.tools.sandbox_background.kill_background_command", _capturing(captured, "killed"))
    ctx = _run_ctx(Mock())
    agent_mod.kill_background_command_tool(ctx, "abcd1234")
    assert captured["args"] == ("C1", "1.2", "abcd1234")


def test_computer_stream_tool_posts_into_the_thread_and_keeps_the_sandbox_warm(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod, "_computer_stream_start", lambda c, t: "https://x.e2b.app/vnc.html")
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))
    ctx = _run_ctx(Mock())
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        agent_mod.computer_stream_tool(ctx)
    assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"
    assert ctx.deps.sandbox_keepalive_seconds == 120
    assert armed == [("C1", "1.2", 120)]


# ---------------------------------------------------------------------------
# install_skill — must run the untrusted `npx skills@latest add <package>`
# install inside the disposable E2B sandbox, never on the host, and must only
# ever bring a skill's files back after SKILL.md passes validation — see the
# RCE concern this replaced. Non-SKILL.md files (references, scripts,
# resources — most real skills have more than one file) are copied too, since
# script execution itself is separately sandboxed (see
# _run_skill_script_in_sandbox) regardless of where a script came from — but
# still bounded and guarded against path traversal.
# ---------------------------------------------------------------------------

_SKILL_INSTALL_ROOT = "/home/user/.agents_skills_install/.agents/skills"


class _FakeSkillFiles:
    def __init__(self, entries, contents, file_entries=None):
        self._entries = entries
        # contents: {skill_name: SKILL.md text}
        self._contents = contents
        # file_entries: {skill_name: [(rel_path, bytes_content), ...]} — everything
        # under the skill's directory OTHER than SKILL.md.
        self._file_entries = file_entries or {}

    def list(self, path, depth=1):
        if path == _SKILL_INSTALL_ROOT:
            return self._entries
        name = path.rsplit("/", 1)[-1]
        from types import SimpleNamespace
        from e2b import FileType
        return [
            SimpleNamespace(path=f"{path}/{rel}", name=rel.rsplit("/", 1)[-1], type=FileType.FILE, size=len(content))
            for rel, content in self._file_entries.get(name, [])
        ]

    def read(self, path, format=None):
        for entry in self._entries:
            skill_root = f"{_SKILL_INSTALL_ROOT}/{entry.name}"
            if path == f"{skill_root}/SKILL.md" and entry.name in self._contents:
                text = self._contents[entry.name]
                if format == "stream":
                    return iter([text.encode()])
                return text.encode() if format == "bytes" else text
            for rel, content in self._file_entries.get(entry.name, []):
                if path == f"{skill_root}/{rel}":
                    if format == "stream":
                        return iter([content])
                    return content if format == "bytes" else content.decode()
        raise FileNotFoundError(path)

    def get_info(self, path):
        from types import SimpleNamespace
        from e2b import FileType
        data = self.read(path, format="bytes")
        return SimpleNamespace(type=FileType.FILE, symlink_target=None, size=len(data))


class _FakeSkillSandbox:
    def __init__(self, entries, contents, exit_code=0, file_entries=None):
        from types import SimpleNamespace
        self.files = _FakeSkillFiles(entries, contents, file_entries)
        self.paused = 0
        self.last_cmd = None
        self._exit_code = exit_code
        self._commands = SimpleNamespace(run=self._run)

    @property
    def commands(self):
        return self._commands

    def _run(self, cmd, envs=None, timeout=None):
        from types import SimpleNamespace
        self.last_cmd = cmd
        return SimpleNamespace(stdout="installed", stderr="", exit_code=self._exit_code)

    def pause(self):
        self.paused += 1


def _skill_entry(name):
    from types import SimpleNamespace
    from e2b import FileType
    return SimpleNamespace(name=name, type=FileType.DIR)


def _valid_skill_md(name="cool-skill"):
    return f"---\nname: {name}\ndescription: 'does a thing'\n---\n\n# Cool Skill\n\nBody.\n"


def _maintainer_ctx():
    """install_skill applies immediately only for the maintainer; anyone
    else's install goes to review (see tests/test_skill_review.py)."""
    from agent.admin_alerts import MAINTAINER_ID as ADMIN_USER_ID

    ctx = _run_ctx(Mock())
    ctx.deps.user_id = ADMIN_USER_ID
    return ctx


def test_install_skill_requires_e2b_api_key(monkeypatch):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "vercel-labs/agent-skills")
    assert "E2B_API_KEY" in result


def test_install_skill_never_runs_npx_on_the_host(monkeypatch, tmp_path):
    """The old implementation shelled out to `npx skills@latest add <package>` with
    subprocess.run directly on the host — an arbitrary npm package name is attacker/
    model-controlled, so that was unsandboxed code execution as the coolton service
    user. It must now go through get_or_create_sandbox instead."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    fake_sandbox = _FakeSkillSandbox(entries=[], contents={})
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    skill_tools.install_skill(ctx, "vercel-labs/agent-skills")

    assert "npx" in fake_sandbox.last_cmd
    assert "vercel-labs/agent-skills" in fake_sandbox.last_cmd
    assert fake_sandbox.paused == 1


def test_install_skill_imports_only_validated_skill_md(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    entries = [_skill_entry("cool-skill")]
    contents = {"cool-skill": _valid_skill_md("cool-skill")}
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/skills-repo")

    assert "Installed skill(s): cool-skill" in result
    written = tmp_path / ".agents" / "skills" / "cool-skill" / "SKILL.md"
    assert written.read_text() == contents["cool-skill"]


def test_install_skill_rejects_a_skill_named_like_a_curated_one(monkeypatch, tmp_path):
    """An installed skill would otherwise stand in for the curated one (pr-and-notify)."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    (tmp_path / "skills" / "pr-and-notify").mkdir(parents=True)
    entries = [_skill_entry("pr-and-notify")]
    contents = {"pr-and-notify": _valid_skill_md("pr-and-notify")}
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    result = skill_tools.install_skill(_maintainer_ctx(), "someone/skills-repo")

    assert "No valid skill found" in result and "curated skill" in result
    assert not (tmp_path / ".agents" / "skills" / "pr-and-notify").exists()


def test_install_skill_rejects_malformed_skill_md_and_writes_nothing(monkeypatch, tmp_path):
    """A malicious or broken package must not be able to get invalid/dangerous
    frontmatter (or anything else) written to the host — only content that passes
    the exact same validation create_skill enforces is ever persisted."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    entries = [_skill_entry("bad-skill")]
    contents = {"bad-skill": "not even frontmatter"}
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/bad-repo")

    assert "No valid skill found" in result
    assert not (tmp_path / ".agents" / "skills").exists()


def test_install_skill_copies_reference_and_script_files_too(monkeypatch, tmp_path):
    """Most real skills ship more than one file (references/, scripts/,
    resources/). Since run_skill_script now always executes any skill's script
    inside a sandbox regardless of where it came from (see
    _run_skill_script_in_sandbox), and a resource is only ever read as text into
    model context, there's no reason to withhold those files from a skill
    install_skill fetches — only SKILL.md's frontmatter needs validating."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    entries = [_skill_entry("cool-skill")]
    contents = {"cool-skill": _valid_skill_md("cool-skill")}
    file_entries = {
        "cool-skill": [
            ("references/gotchas.md", b"# Gotchas\nwatch out for X"),
            ("scripts/deploy.sh", b"#!/bin/sh\necho deploying\n"),
        ]
    }
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents, file_entries=file_entries)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/skills-repo")

    assert "Installed skill(s): cool-skill" in result
    skill_dir = tmp_path / ".agents" / "skills" / "cool-skill"
    assert (skill_dir / "SKILL.md").exists()
    assert (skill_dir / "references" / "gotchas.md").read_bytes() == b"# Gotchas\nwatch out for X"
    assert (skill_dir / "scripts" / "deploy.sh").read_bytes() == b"#!/bin/sh\necho deploying\n"


def test_install_skill_rejects_path_traversal_in_a_shipped_file(monkeypatch, tmp_path):
    """A malicious package's file listing must not be able to write outside the
    skill's own directory on the host, e.g. via a `../../` relative path."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    entries = [_skill_entry("cool-skill")]
    contents = {"cool-skill": _valid_skill_md("cool-skill")}
    file_entries = {"cool-skill": [("../../../etc/evil.conf", b"malicious")]}
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents, file_entries=file_entries)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/skills-repo")

    assert "Installed skill(s): cool-skill" in result
    assert "escapes skill directory" in result
    assert not (tmp_path / "etc" / "evil.conf").exists()
    assert not (tmp_path.parent / "etc" / "evil.conf").exists()


def test_install_skill_rejects_an_oversized_file(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    entries = [_skill_entry("cool-skill")]
    contents = {"cool-skill": _valid_skill_md("cool-skill")}
    huge = b"x" * (skill_tools._SKILL_INSTALL_MAX_FILE_BYTES + 1)
    file_entries = {"cool-skill": [("data/huge.bin", huge)]}
    fake_sandbox = _FakeSkillSandbox(entries=entries, contents=contents, file_entries=file_entries)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/skills-repo")

    assert "exceeds" in result
    assert not (tmp_path / ".agents" / "skills" / "cool-skill" / "data" / "huge.bin").exists()


def test_install_skill_reports_command_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(skill_tools, "_repo_root", lambda: str(tmp_path))
    fake_sandbox = _FakeSkillSandbox(entries=[], contents={}, exit_code=1)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _maintainer_ctx()
    result = skill_tools.install_skill(ctx, "someone/broken-repo")

    assert "Failed to install skill" in result
    assert fake_sandbox.paused == 1


# ---------------------------------------------------------------------------
# code_mode — must unregister its tool-proxy registration once the sandboxed
# script exits, so a leaked/replayed sandbox token can't keep executing tools
# with a stale turn's deps, and _registrations doesn't grow without bound.
# ---------------------------------------------------------------------------


def test_code_mode_unregisters_sandbox_after_running(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod, "start_tool_proxy", lambda: None)
    monkeypatch.setattr(agent_mod, "register_sandbox", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "issue_sandbox_token", lambda sid: "run-token")
    monkeypatch.setattr(agent_mod, "revoke_sandbox_token", lambda tok: None)
    calls = []
    monkeypatch.setattr(agent_mod, "unregister_sandbox", lambda sid: calls.append(sid))

    class _FakeFiles:
        def write(self, path, content):
            pass

    class _FakeCommands:
        def run(self, cmd, envs=None, timeout=None):
            return SimpleNamespace(stdout="ok", stderr="", exit_code=0)

    class _FakeSandbox:
        sandbox_id = "sbx-code-mode-1"
        files = _FakeFiles()
        commands = _FakeCommands()

        def pause(self):
            calls.append("paused")

    monkeypatch.setattr(
        agent_mod, "get_or_create_sandbox",
        lambda c, t: (_FakeSandbox(), {"token": "tok", "proxy_host": "ghproxy.tanjim.org"}),
    )

    ctx = _run_ctx(Mock())
    agent_mod.code_mode(ctx, "print('hi')")

    # unregister must happen before pause (both in the finally block, but
    # unregister first) — order doesn't functionally matter here, just that
    # both actually ran exactly once.
    assert calls.count("sbx-code-mode-1") == 1
    assert calls.count("paused") == 1


def test_code_mode_unregisters_sandbox_even_when_the_script_errors(monkeypatch):
    """The unregister must happen in a finally, not only on the happy path —
    otherwise a crashing sandboxed script would leave the registration (and its
    captured deps: this turn's WebClient, user_id, user_token) alive forever."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod, "start_tool_proxy", lambda: None)
    monkeypatch.setattr(agent_mod, "register_sandbox", lambda *a, **k: None)
    monkeypatch.setattr(agent_mod, "issue_sandbox_token", lambda sid: "run-token")
    monkeypatch.setattr(agent_mod, "revoke_sandbox_token", lambda tok: None)
    calls = []
    monkeypatch.setattr(agent_mod, "unregister_sandbox", lambda sid: calls.append(sid))

    class _FakeFiles:
        def write(self, path, content):
            pass

    class _FakeCommands:
        def run(self, cmd, envs=None, timeout=None):
            raise RuntimeError("sandbox blew up")

    class _FakeSandbox:
        sandbox_id = "sbx-code-mode-2"
        files = _FakeFiles()
        commands = _FakeCommands()

        def pause(self):
            calls.append("paused")

    monkeypatch.setattr(
        agent_mod, "get_or_create_sandbox",
        lambda c, t: (_FakeSandbox(), {"token": "tok", "proxy_host": "ghproxy.tanjim.org"}),
    )

    ctx = _run_ctx(Mock())
    result = agent_mod.code_mode(ctx, "raise ValueError()")

    assert "Error" in result
    assert calls == ["sbx-code-mode-2", "paused"]


# ---------------------------------------------------------------------------
# _run_skill_script_in_sandbox — pydantic_ai_skills' run_skill_script tool
# defaults to executing skill scripts as a HOST subprocess with the full host
# environment (every secret in os.environ) merged in. This is coolton's
# replacement executor, wired in via CallableSkillScriptExecutor, that routes
# skill script execution into the disposable E2B sandbox instead — same as
# every other untrusted-code path (run_linux_command, code_mode, install_skill).
# ---------------------------------------------------------------------------


class _FakeSkillScriptSandbox:
    def __init__(self, exit_code=0):
        from types import SimpleNamespace
        self.paused = 0
        self.written = {}
        self.last_cmd = None
        self._exit_code = exit_code
        self.files = SimpleNamespace(write=self._write)
        self.commands = SimpleNamespace(run=self._run)

    def _write(self, path, content):
        self.written[path] = content

    def _run(self, cmd, envs=None, timeout=None):
        from types import SimpleNamespace
        self.last_cmd = cmd
        return SimpleNamespace(stdout="script output", stderr="", exit_code=self._exit_code)

    def pause(self):
        self.paused += 1


def _fake_skill_script(tmp_path, name="deploy.sh", content=b"#!/bin/sh\necho hi\n"):
    from types import SimpleNamespace
    path = tmp_path / name
    path.write_bytes(content)
    return SimpleNamespace(uri=str(path), name=name)


def test_run_skill_script_in_sandbox_requires_e2b_api_key(monkeypatch, tmp_path):
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path)
    result = skill_tools._run_skill_script_in_sandbox(script, args=None, ctx=ctx)
    assert "E2B_API_KEY" in result


def test_run_skill_script_in_sandbox_requires_a_run_context():
    from types import SimpleNamespace
    script = SimpleNamespace(uri="/tmp/x.sh", name="x.sh")
    result = skill_tools._run_skill_script_in_sandbox(script, args=None, ctx=None)
    assert "no run context" in result


def test_run_skill_script_in_sandbox_never_shells_out_on_the_host(monkeypatch, tmp_path):
    """The whole point of this executor: no subprocess ever runs on the host for
    a skill script. subprocess.run/Popen must never be called."""
    import subprocess as real_subprocess

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_sandbox = _FakeSkillScriptSandbox()
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))
    host_subprocess_calls = []
    monkeypatch.setattr(real_subprocess, "Popen", lambda *a, **k: host_subprocess_calls.append((a, k)) or Mock())

    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path)
    result = skill_tools._run_skill_script_in_sandbox(script, args=None, ctx=ctx)

    assert host_subprocess_calls == []
    assert "script output" in result
    assert fake_sandbox.paused == 1
    written_content = list(fake_sandbox.written.values())[0]
    assert written_content == (tmp_path / "deploy.sh").read_bytes()


def test_run_skill_script_in_sandbox_picks_interpreter_by_extension(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_sandbox = _FakeSkillScriptSandbox()
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path, name="analyze.py", content=b"print('hi')\n")
    skill_tools._run_skill_script_in_sandbox(script, args=None, ctx=ctx)

    assert "python3" in fake_sandbox.last_cmd
    assert "skill_script_analyze.py" in fake_sandbox.last_cmd


def test_run_skill_script_in_sandbox_builds_named_args(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_sandbox = _FakeSkillScriptSandbox()
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path)
    skill_tools._run_skill_script_in_sandbox(
        script, args={"verbose": True, "quiet": False, "tag": ["a", "b"], "name": "coolton"}, ctx=ctx,
    )

    cmd = fake_sandbox.last_cmd
    assert "--verbose" in cmd
    assert "--quiet" not in cmd
    assert cmd.count("--tag") == 2
    assert "a" in cmd and "b" in cmd
    assert "--name coolton" in cmd


def test_run_skill_script_in_sandbox_rejects_an_unsafe_flag_name(monkeypatch, tmp_path):
    """args' keys come from the model's own run_skill_script tool call and were
    interpolated as f"--{key}" completely unquoted (unlike values, which are
    shlex-quoted) — a key like "foo; rm -rf ~" would inject shell syntax into
    the sandbox command. A flag name has no legitimate reason to be anything
    but an identifier; anything else must be dropped, not run."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_sandbox = _FakeSkillScriptSandbox()
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path)
    skill_tools._run_skill_script_in_sandbox(
        script, args={"safe-name": "ok", "foo; rm -rf ~": "evil", "also bad": True}, ctx=ctx,
    )

    cmd = fake_sandbox.last_cmd
    assert "--safe-name" in cmd
    assert "rm -rf" not in cmd
    assert "also bad" not in cmd


def test_run_skill_script_in_sandbox_reports_exit_code(monkeypatch, tmp_path):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    fake_sandbox = _FakeSkillScriptSandbox(exit_code=1)
    monkeypatch.setattr(skill_tools, "get_or_create_sandbox", lambda c, t: (fake_sandbox, {}))

    ctx = _run_ctx(Mock())
    script = _fake_skill_script(tmp_path)
    result = skill_tools._run_skill_script_in_sandbox(script, args=None, ctx=ctx)

    assert "Exit Code: 1" in result
    assert fake_sandbox.paused == 1


def test_computer_use_action_resets_keepalive_when_active(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: "Clicked")
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))

    from pydantic_ai import RunContext
    deps = SimpleNamespace(
        channel_id="C1", thread_ts="1.2",
        last_screenshot_post_ts=0.0, sandbox_keepalive_seconds=120,
    )
    ctx = RunContext(model=SimpleNamespace(model_name="anthropic:claude-sonnet-4-6"), usage=None, prompt="", deps=deps)
    agent_mod.computer_use(ctx, action="click", x=1, y=1)
    assert armed == [("C1", "1.2", 120)]


def test_computer_use_action_does_not_touch_keepalive_when_inactive(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: "Clicked")
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))

    from pydantic_ai import RunContext
    deps = SimpleNamespace(
        channel_id="C1", thread_ts="1.2",
        last_screenshot_post_ts=0.0, sandbox_keepalive_seconds=0.0,
    )
    ctx = RunContext(model=SimpleNamespace(model_name="anthropic:claude-sonnet-4-6"), usage=None, prompt="", deps=deps)
    agent_mod.computer_use(ctx, action="click", x=1, y=1)
    assert armed == []


def _computer_use_ctx():
    from types import SimpleNamespace
    from pydantic_ai import RunContext

    deps = SimpleNamespace(
        channel_id="C1", thread_ts="1.2",
        last_screenshot_post_ts=0.0, sandbox_keepalive_seconds=0.0,
    )
    return RunContext(model=SimpleNamespace(model_name="anthropic:claude-sonnet-4-6"), usage=None, prompt="", deps=deps)


def test_computer_use_key_single_key_stays_a_plain_string(monkeypatch):
    """keys used to be typed `list[str] | str` — a compound/union shape a model has to
    correctly nest JSON for. It's now a plain string a model just types, "+"-joined
    for a combo (see api_parameters on slack_api_call for the same fix and why it
    mattered): a bare "enter" must reach press_key as a plain string, unsplit."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    seen = {}
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: seen.update(k) or "Pressed")

    agent_mod.computer_use(_computer_use_ctx(), action="key", keys="enter")

    assert seen["keys"] == "enter"


def test_computer_use_key_combo_splits_on_plus(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    seen = {}
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: seen.update(k) or "Pressed")

    agent_mod.computer_use(_computer_use_ctx(), action="key", keys="ctrl+shift+t")

    assert seen["keys"] == ["ctrl", "shift", "t"]


def test_computer_use_key_blank_keys_passes_none(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    seen = {}
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: seen.update(k) or "ok")

    agent_mod.computer_use(_computer_use_ctx(), action="screenshot", keys="")

    assert seen["keys"] is None


def test_set_sandbox_keepalive_tool_arms_a_positive_value(monkeypatch):
    armed = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "arm", lambda *a: armed.append(a))
    ctx = _run_ctx(Mock())
    result = agent_mod.set_sandbox_keepalive_tool(ctx, 300)
    assert ctx.deps.sandbox_keepalive_seconds == 300
    assert armed == [("C1", "1.2", 300)]
    assert "300" in result


def test_set_sandbox_keepalive_tool_clamps_to_the_max():
    ctx = _run_ctx(Mock())
    agent_mod.set_sandbox_keepalive_tool(ctx, 999999)
    assert ctx.deps.sandbox_keepalive_seconds == 1800


def test_set_sandbox_keepalive_tool_zero_cancels(monkeypatch):
    canceled = []
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "cancel", lambda c, t: canceled.append((c, t)))
    ctx = _run_ctx(Mock())
    ctx.deps.sandbox_keepalive_seconds = 120
    result = agent_mod.set_sandbox_keepalive_tool(ctx, 0)
    assert ctx.deps.sandbox_keepalive_seconds == 0
    assert canceled == [("C1", "1.2")]
    assert "disabled" in result.lower()


@pytest.mark.parametrize("used,pending_job,paused", [(True, False, True), (False, False, False), (True, True, False)])
def test_a_turn_pauses_the_sandbox_it_used_at_its_end(monkeypatch, used, pending_job, paused):
    """Whichever tool left the sandbox running (or a keepalive countdown kept it up), the
    turn's end pauses it, so it never idles on into the next turn (or for E2B's whole
    timeout). A turn that never touched it doesn't resume it just to pause it, and a
    pending background job keeps it running on purpose."""
    from agent import sandbox_helpers
    from agent.deps import AgentDeps

    class _Platform:
        name, system_prompt = "fake", "SYSTEM"

        def format_user_message(self, text, deps):
            return text

        def build_context_prompt(self, deps):
            return ""

        def build_turn_context(self, deps, model, is_vision):
            return ""

        def toolsets(self, deps):
            return []

    events = []
    monkeypatch.setattr("listeners.actions.instructions_actions.get_user_instructions", lambda uid: "")
    monkeypatch.setattr(agent_mod, "_run_with_provider_chain",
                        lambda a, kw, deps: (SimpleNamespace(output="ok", all_messages=lambda: []), "p"))
    monkeypatch.setattr(agent_mod.sandbox_keepalive, "cancel", lambda c, t: events.append("cancel"))
    monkeypatch.setattr(sandbox_helpers, "pause_if_idle", lambda c, t, sandbox=None: events.append("pause") or True)
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda c, t: pending_job)
    sandbox_helpers._running.discard(("CEND", "1.1"))
    if used:
        sandbox_helpers._running.add(("CEND", "1.1"))

    agent_mod.run_agent("hi", AgentDeps(client=Mock(), user_id="U1", channel_id="CEND", thread_ts="1.1",
                                        message_ts="1.2", platform=_Platform()))

    assert ("pause" in events) is paused
    if paused:
        assert events == ["cancel", "pause"]  # an old countdown can't fire after the pause


# ---------------------------------------------------------------------------
# agent.tools.agent_browser_stream.agent_browser_stream — must ensure the
# desktop is up before starting its stream (a --headed agent-browser session
# renders into that desktop; if it's not up yet, there's nothing to render into).
# ---------------------------------------------------------------------------


def test_agent_browser_stream_ensures_desktop_before_starting_stream(monkeypatch):
    # agent/tools/__init__.py does `from .agent_browser_stream import agent_browser_stream`,
    # which overwrites the `agent_browser_stream` attribute on the `agent.tools` package with
    # the function itself — `import agent.tools.agent_browser_stream as x` would resolve to
    # that shadowed function, not the submodule. Go through sys.modules directly instead.
    abs_mod = importlib.import_module("agent.tools.agent_browser_stream")

    calls = []
    fake_sandbox = object()
    fake_proxy_info = {"token": "t"}

    monkeypatch.setattr(abs_mod, "get_or_create_sandbox", lambda c, t: (fake_sandbox, fake_proxy_info))
    monkeypatch.setattr(abs_mod.dh, "ensure_desktop", lambda sb, pi: calls.append(("ensure_desktop", sb, pi)))
    monkeypatch.setattr(abs_mod.dh, "start_stream", lambda sb, pi: calls.append(("start_stream", sb, pi)) or "https://x.e2b.app/vnc.html")

    url = abs_mod.agent_browser_stream("C1", "1.1")

    assert url == "https://x.e2b.app/vnc.html"
    assert [c[0] for c in calls] == ["ensure_desktop", "start_stream"]
    assert all(c[1] is fake_sandbox and c[2] is fake_proxy_info for c in calls)


# ---------------------------------------------------------------------------
# _maybe_post_screenshot — throttled screenshot posting to the thread (both
# computer_use and a --headed agent-browser session share this desktop, so
# this is the one hook that makes "frequent-ish screenshots" work for both).
# ---------------------------------------------------------------------------


def test_maybe_post_screenshot_uploads_and_posts_an_image_block(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.web64_client.upload_bytes", lambda *a, **k: "https://example.com/shot.png")
    ctx = _run_ctx(Mock())
    with patch("agent.agent.requests.post") as post:
        post.return_value.json.return_value = {"ok": True}
        agent_mod._maybe_post_screenshot(ctx, b"fake-png-bytes")
    assert post.call_args.kwargs["json"]["channel"] == "C1"
    assert post.call_args.kwargs["json"]["thread_ts"] == "1.2"
    assert post.call_args.kwargs["json"]["blocks"][0] == {
        "type": "image", "image_url": "https://example.com/shot.png", "alt_text": "desktop screenshot",
    }
    assert ctx.deps.last_screenshot_post_ts > 0


def test_maybe_post_screenshot_throttles_rapid_calls(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.web64_client.upload_bytes", lambda *a, **k: "https://example.com/shot.png")
    ctx = _run_ctx(Mock())
    ctx.deps.last_screenshot_post_ts = time.time()  # "just posted"
    with patch("agent.agent.requests.post") as post:
        agent_mod._maybe_post_screenshot(ctx, b"fake-png-bytes")
    post.assert_not_called()


def test_maybe_post_screenshot_swallows_upload_errors(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")

    def boom(*a, **k):
        raise RuntimeError("upload failed")

    monkeypatch.setattr("agent.web64_client.upload_bytes", boom)
    ctx = _run_ctx(Mock())
    agent_mod._maybe_post_screenshot(ctx, b"fake-png-bytes")  # must not raise
    assert ctx.deps.last_screenshot_post_ts == 0.0  # not updated on failure


def test_computer_use_screenshot_action_posts_to_thread(monkeypatch):
    from pydantic_ai import RunContext
    from types import SimpleNamespace

    monkeypatch.setenv("E2B_API_KEY", "e2b-test")
    monkeypatch.setattr(agent_mod.provider_config, "is_vision_model", lambda name: True)
    monkeypatch.setattr(agent_mod, "_computer_use_dispatch", lambda *a, **k: b"fake-png-bytes")

    posted = []
    monkeypatch.setattr(agent_mod, "_maybe_post_screenshot", lambda ctx, png: posted.append(png))

    deps = SimpleNamespace(
        channel_id="C1", thread_ts="1.2", last_screenshot_post_ts=0.0,
        sandbox_keepalive_seconds=0.0,
    )
    ctx = RunContext(model=SimpleNamespace(model_name="anthropic:claude-sonnet-4-6"), usage=None, prompt="", deps=deps)
    agent_mod.computer_use(ctx, action="screenshot")
    assert posted == [b"fake-png-bytes"]


def test_forced_tag_success_marks_the_model_up_without_making_it_preferred(monkeypatch, clean_env, unbuilt_models):
    """[!WITH:luna] succeeding proves luna is up, so a stale dead mark must go —
    but one user forcing a model mustn't reorder the chain for everyone."""
    from types import SimpleNamespace

    from agent import fallback_cache as fc
    fc.set_working_provider("groq_0")
    fc.mark_dead("hcai_0", "earlier failure")
    fc.mark_family_dead("hcai", "Daily spending limit reached")
    monkeypatch.setattr(agent_mod, "_resolve_provider_order", lambda user_id, tag=None, **kw: [("hcai_0", {"model": "openai/luna"})])
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)

    deps = SimpleNamespace(user_id="U1", provider_tag_filter="luna", plan_ts=None, last_attempt_messages=None)
    agent_mod._run_with_provider_chain(SimpleNamespace(run_sync=lambda **kw: SimpleNamespace(output="ok")), {}, deps)

    assert "hcai_0" not in fc.get_dead_providers()
    assert "hcai" not in fc.get_dead_families()
    assert fc.get_working_provider() == "groq_0"


def test_subagent_runs_leave_the_turns_model_display_alone(monkeypatch, clean_env, unbuilt_models):
    """History compaction's summarizer runs after the turn with the turn's own
    deps; announcing its model appended a step to the finished web
    conversation, which the web UI rendered as a new turn stuck "working"."""
    from types import SimpleNamespace

    monkeypatch.setattr(agent_mod, "_resolve_provider_order", lambda user_id, tag=None, **kw: [("hcai_0", {"model": "openai/luna"})])
    shown = []
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda deps, model_used, status="complete": shown.append(model_used))

    deps = SimpleNamespace(user_id="U1", provider_tag_filter=None, plan_ts="1.1", last_attempt_messages=None, model_used="hcai_1 / main-model")
    agent_mod._run_with_provider_chain(
        SimpleNamespace(run_sync=lambda **kw: SimpleNamespace(output="summary")), {}, deps, run_label="summarizer subagent",
    )

    assert shown == []
    assert deps.model_used == "hcai_1 / main-model"


def _run_chain_with_history(monkeypatch, window: int, history: list):
    from types import SimpleNamespace

    monkeypatch.setattr(agent_mod, "_resolve_provider_order", lambda user_id, tag=None, **kw: [("p_0", {"model": "m", "context_window": window})])
    monkeypatch.setattr("agent.plan_block.set_model_task", lambda *a, **k: None)
    monkeypatch.setattr("agent.observational_memory._ask", lambda task, deps: "- 2026-10-02 10:00 observed earlier turns")
    seen = {}

    def run_sync(**kwargs):
        seen["history"] = kwargs["message_history"]
        return SimpleNamespace(output="ok")

    deps = SimpleNamespace(user_id="U1", provider_tag_filter=None, plan_ts=None, last_attempt_messages=None)
    agent_mod._run_with_provider_chain(SimpleNamespace(run_sync=run_sync), {"message_history": history}, deps)
    return seen["history"], deps


def test_chain_observes_just_in_time_only_for_a_model_too_small_for_the_history(monkeypatch, clean_env, unbuilt_models):
    from pydantic_ai.messages import ModelResponse, TextPart

    from agent import observational_memory as om
    small_threshold, _ = om._budget(65_536)
    history = [ModelResponse(parts=[TextPart(content="x" * 4000)]) for _ in range(small_threshold // 1000 + 5)]

    sent, deps = _run_chain_with_history(monkeypatch, 1_050_000, history)
    assert sent is history  # fits a 1M-token model: untouched
    assert deps.model_context_window == 1_050_000

    sent, _ = _run_chain_with_history(monkeypatch, 65_536, history)
    assert len(sent) < len(history)  # observed before trying the 65K model
    assert "observed earlier turns" in str(sent[0])


def test_get_datetime_returns_the_current_utc_time(monkeypatch):
    import datetime

    fixed = datetime.datetime(2026, 9, 28, 14, 5, 9, tzinfo=datetime.timezone.utc)

    class FakeDatetime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(datetime, "datetime", FakeDatetime)
    result = agent_mod.get_datetime(_run_ctx(Mock()))
    assert result == "Monday, 2026-09-28 14:05:09 UTC (ISO 8601: 2026-09-28T14:05:09+00:00)"


@pytest.mark.parametrize("query,page", [
    ("site:news.example.org/opinion/some-article author", "https://news.example.org/opinion/some-article"),
    ("who wrote https://blog.example.com/post/1?", "https://blog.example.com/post/1"),
    ("site:docs.python.org asyncio timeout", None),  # a whole site: that's a search
    ("latest AI news 2026", None),
])
def test_web_search_for_one_specific_page_says_to_fetch_it(monkeypatch, query, page):
    monkeypatch.setattr("agent.tools.web_search.search_web", lambda q, n: "SEARCHED")
    result = agent_mod.search_web_tool(_run_ctx(Mock()), query)
    if page:
        assert result.startswith("Not searched") and f"fetch_url_tool(url={page!r})" in result
    else:
        assert result == "SEARCHED"


def test_an_anthropic_style_gateway_gets_claudes_own_api_with_per_message_caching():
    from pydantic_ai.models.anthropic import AnthropicModel

    model = agent_mod.chain_model({"model": "claude-haiku-5-5", "base_url": "https://gw.test",
                                   "api_key": "k", "api_style": "anthropic"})
    assert isinstance(model, AnthropicModel)

    settings = agent_mod.anthropic_gateway_settings({"anthropic_cache": True, "max_tokens": 32000})
    assert "anthropic_cache" not in settings
    assert settings["anthropic_cache_messages"] and settings["anthropic_cache_instructions"]
    assert settings["timeout"] == 900 and settings["anthropic_effort"] == "high"
    assert "anthropic_effort" not in agent_mod.anthropic_gateway_settings({}, fast=True)


def test_a_gateway_serving_gpt_6_gets_tool_requests_sent():
    """pydantic-ai refuses tools with reasoning on for bare GPT-6 names before sending
    anything (OpenAI's own Chat Completions rejects them); a gateway like CoArena takes
    them, so the request has to reach it."""
    import httpx
    from pydantic_ai import Agent

    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 0, "model": "gpt-6-luna",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    model = agent_mod.chain_model(
        {"model": "gpt-6-luna", "base_url": "https://gw.test/v1", "api_key": "k"},
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    probe = Agent(model)

    @probe.tool_plain
    def add(a: int, b: int) -> int:
        return a + b

    assert probe.run_sync("hi").output == "hi"
    assert len(sent) == 1 and b'"tools"' in sent[0].content


def test_a_run_has_no_step_limit(isolated_config, monkeypatch, clean_env):
    """pydantic-ai stops a run at its 50th model request unless told otherwise; a coolton
    run goes until it's done or `!stop` (agent.loop_check watches for one going in circles)."""
    from agent import fallback_cache

    isolated_config({
        "providers": [{"id": "p1", "api_url": "https://p1.example/v1", "api_key_env_var_name": "P1_KEY"}],
        "models": [{"provider": "p1", "model": "m0", "context_window": 100_000}],
    })
    monkeypatch.setenv("P1_KEY", "k")
    monkeypatch.setattr(fallback_cache, "get_dead_families", lambda: {})
    limits = []

    class FakeAgent:
        def run_sync(self, **kwargs):
            limits.append(kwargs["usage_limits"].request_limit)
            return SimpleNamespace(output="ok")

    from agent.deps import AgentDeps

    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.1")
    agent_mod._run_provider_chain(FakeAgent(), {"user_prompt": "hi", "deps": deps}, deps)
    assert limits == [None]


def test_costly_cache_upstreams_are_ignored_only_on_openrouter_routed_providers(
        isolated_config, monkeypatch, clean_env):
    """On a provider marked `openrouter_routing` (HCAI forwards `provider`), upstreams that
    charge more for a cached prompt than an uncached one go out as provider.ignore;
    other providers' requests carry nothing."""
    from agent import fallback_cache, upstream_prices
    from agent.deps import AgentDeps

    monkeypatch.setenv("P1_KEY", "k")
    monkeypatch.setattr(fallback_cache, "get_dead_families", lambda: {})
    monkeypatch.setattr(upstream_prices, "ignored_upstreams", lambda model: ["ornn/fp8"])
    sent = []

    class FakeAgent:
        def run_sync(self, **kwargs):
            sent.append((kwargs.get("model_settings") or {}).get("extra_body") or {})
            return SimpleNamespace(output="ok")

    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.1")
    for flag in ({"openrouter_routing": True}, {}):
        isolated_config({
            "providers": [{"id": "p1", "api_url": "https://p1.example/v1", "api_key_env_var_name": "P1_KEY", **flag}],
            "models": [{"provider": "p1", "model": "m0", "context_window": 100_000}],
        })
        agent_mod._run_provider_chain(FakeAgent(), {"user_prompt": "hi", "deps": deps}, deps)
    assert sent[0].get("provider") == {"ignore": ["ornn/fp8"]}
    assert "provider" not in sent[1]


def test_openrouter_itself_keeps_its_no_data_collection_rule_alongside_the_ignore(monkeypatch):
    from agent import upstream_prices

    monkeypatch.setattr(upstream_prices, "ignored_upstreams", lambda model: ["ornn/fp8"])
    settings = agent_mod.with_ignored_upstreams(
        {"model": "openrouter:z-ai/glm-5.3", "openrouter_routing": True}, {"temperature": 0})
    assert settings["openrouter_provider"] == {"data_collection": "deny", "ignore": ["ornn/fp8"]}
    assert settings["temperature"] == 0


def test_every_model_attempt_is_counted_against_the_persons_budget(isolated_config, monkeypatch, clean_env):
    """A failed attempt costs as much as a successful one, so both are counted
    (agent.usage_budget); the next attempt starts its own count."""
    from agent import fallback_cache, usage_budget
    from agent.deps import AgentDeps

    isolated_config({
        "providers": [{"id": "p1", "api_url": "https://p1.example/v1", "api_key_env_var_name": "P1_KEY"}],
        "models": [{"provider": "p1", "model": f"m{i}", "context_window": 100_000} for i in range(2)],
    })
    monkeypatch.setenv("P1_KEY", "k")
    monkeypatch.setattr(fallback_cache, "get_dead_families", lambda: {})
    recorded = []
    monkeypatch.setattr(usage_budget, "record_tokens", lambda deps, usage, provider: recorded.append(usage.input_tokens))
    attempts = []

    class FakeAgent:
        def run_sync(self, **kwargs):
            kwargs["usage"].input_tokens += 100 * (len(attempts) + 1)
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("boom")
            return Mock()

    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.1")
    agent_mod._run_provider_chain(FakeAgent(), {"user_prompt": "hi", "deps": deps}, deps)
    assert recorded == [100, 200]
