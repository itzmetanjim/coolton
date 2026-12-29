"""Shared fixtures.

`isolated_config` swaps agent.provider_config's module-level cache for a
throwaway providers.json for the duration of a test, then resets it. Tests
for provider-selection *logic* (tag filtering, BYOK ordering, vision
matching, env-var wiring, ...) should build a small synthetic config with
this rather than asserting against the real providers.json's actual
content — the real file changes routinely (models get added/removed/
renamed as providers go down or better options show up), and a test that
hardcodes today's specific tags/model ids just breaks in lockstep with
every such edit without having caught anything the edit itself didn't
already need eyeballing. A test that instead makes up its own "p1"/"m1"
fixture data keeps testing the exact same logic and never needs to change
for that reason again.

The one exception is a genuine data-completeness/structural check on the
real config itself (e.g. "every model declares a context_window") — those
intentionally read the live providers.json and should keep doing so.

`_isolated_leave_thread_store` (autouse) points agent.leave_thread_store at a
per-test temp file. Handler tests (message/app_mention, policy opt-in) join
threads as a side effect; without this they wrote leave_thread_store.json
into the working directory, and the "joined" threads it recorded leaked into
later runs (e.g. making a thread look engaged that a test expects not to be).
"""

import json
import os
import socket

import pytest

# agent.admin_alerts reads its admin list once, at import: give the tests one.
os.environ.setdefault("COOLTON_ADMIN_USER_IDS", "UADMIN1,UADMIN2")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# The live bot runs on the same host as the test suite, and its code-mode tool proxy
# holds the default port once anyone has used code mode (agent.tool_proxy).
os.environ.setdefault("COOLTON_TOOL_PROXY_PORT", str(_free_port()))

from agent import byok_store, fallback_cache, feedback_store, leave_thread_store, provider_config  # noqa: E402


def _fake_resolve_host(hostname: str) -> list[str]:
    """No real DNS in tests: an IP stays itself, `*.invalid` doesn't resolve, and any
    other name resolves to one public address."""
    import ipaddress

    try:
        return [str(ipaddress.ip_address(hostname))]
    except ValueError:
        return [] if hostname.endswith(".invalid") else ["93.184.216.34"]


@pytest.fixture(autouse=True)
def _no_real_dns(monkeypatch):
    """Endpoint URLs are checked against every address their host resolves to
    (agent.byok_store.validate_endpoint_url); tests use made-up hosts."""
    monkeypatch.setattr(byok_store, "_resolve_host", _fake_resolve_host)


@pytest.fixture(autouse=True)
def _no_real_hackclub_directory(request, monkeypatch):
    """get_user_info asks Hackatime and Hack Club Auth about the person
    (agent.tools.hackclub_directory); tests don't reach them, except that module's own."""
    if request.module.__name__.endswith("test_hackclub_directory"):
        return
    from agent.tools import hackclub_directory
    monkeypatch.setattr(hackclub_directory, "directory_lines", lambda *a, **k: [])


@pytest.fixture(autouse=True)
def _relevance_gate_answers(request, monkeypatch):
    """Messages in followed threads are checked by a small model (agent.relevance_gate);
    elsewhere in the tests they're always for coolton."""
    if request.module.__name__.endswith("test_relevance_gate"):
        return
    from agent import relevance_gate
    monkeypatch.setattr(relevance_gate, "should_answer", lambda *a, **k: True)


@pytest.fixture(autouse=True)
def _no_real_upstream_prices(monkeypatch):
    """No test asks OpenRouter for prices: every model has no costly upstreams and an
    empty cache (tests/test_upstream_prices.py fakes the fetch itself)."""
    from agent import upstream_prices

    monkeypatch.setattr(upstream_prices, "_cache", {})
    monkeypatch.setattr(upstream_prices, "_refreshing", set())
    monkeypatch.setattr(upstream_prices, "_fetch", lambda slug, timeout: [])


@pytest.fixture(autouse=True)
def _isolated_maintenance_files(tmp_path, monkeypatch):
    """The maintenance run's state and the probe history live in tmp, never the repo."""
    from agent import maintenance, provider_probe

    monkeypatch.setattr(maintenance, "STATE_FILE", str(tmp_path / "maintenance_state.json"))
    monkeypatch.setattr(provider_probe, "PROBE_HISTORY_FILE", str(tmp_path / "provider_probe_history.json"))


@pytest.fixture(autouse=True)
def _isolated_usage_budget(tmp_path, monkeypatch):
    """Turns count tokens and sandbox time per person (agent.usage_budget), and every
    message is checked against triggers (agent.triggers)."""
    from agent import triggers, usage_budget
    monkeypatch.setattr(usage_budget, "BUDGET_FILE", str(tmp_path / "usage_budget.json"))
    monkeypatch.setattr(triggers, "TRIGGERS_FILE", str(tmp_path / "triggers.json"))
    monkeypatch.setattr(triggers, "_watched", None)
    monkeypatch.setattr(triggers, "_watched_mtime", None)
    from agent import polls
    monkeypatch.setattr(polls, "POLLS_FILE", str(tmp_path / "polls.json"))
    usage_budget._sandbox_payer.clear()
    usage_budget._running_since.clear()
    usage_budget._last_connected.clear()


@pytest.fixture(autouse=True)
def _isolated_voice_clip_cache(tmp_path, monkeypatch):
    """Clip transcripts are cached by file id (agent.voice_clips)."""
    from agent import voice_clips
    monkeypatch.setattr(voice_clips, "CACHE_FILE", str(tmp_path / "voice_clip_transcripts.json"))


@pytest.fixture(autouse=True)
def _isolated_created_slack_files(tmp_path, monkeypatch):
    from agent import created_slack_files
    monkeypatch.setattr(created_slack_files, "CREATED_SLACK_FILES_FILE", str(tmp_path / "created_slack_files.json"))


@pytest.fixture(autouse=True)
def _isolated_subagent_transcripts(tmp_path, monkeypatch):
    from agent import subagent_transcripts
    monkeypatch.setattr(subagent_transcripts, "DIRECTORY", str(tmp_path / "subagent_transcripts"))


@pytest.fixture(autouse=True)
def _isolated_policy_consents(tmp_path, monkeypatch):
    """Opt-in prompts are throttled per person (agent.policy_consent): one test's prompt
    must not hold back the next test's."""
    from agent import policy_consent
    monkeypatch.setattr(policy_consent, "_STORE_PATH", tmp_path / "policy_consents.json")


@pytest.fixture(autouse=True)
def _isolated_sandbox_proxy_tokens(tmp_path, monkeypatch):
    from agent import sandbox_helpers
    monkeypatch.setattr(sandbox_helpers, "PROXY_TOKENS_FILE", str(tmp_path / "sandbox_proxy_tokens.json"))


@pytest.fixture(autouse=True)
def _isolated_leave_thread_store(tmp_path, monkeypatch):
    monkeypatch.setattr(leave_thread_store, "LEAVE_THREAD_STORE_FILE", str(tmp_path / "leave_thread_store.json"))


@pytest.fixture(autouse=True)
def _isolated_thread_pins(tmp_path, monkeypatch):
    """Every turn reads its thread's pins (agent.thread_pins)."""
    from agent import thread_pins
    monkeypatch.setattr(thread_pins, "PINS_FILE", str(tmp_path / "thread_pins.json"))


@pytest.fixture(autouse=True)
def _no_real_rfc_tags(tmp_path, monkeypatch):
    """RFC 2i tags (agent.rfc_tags) are read from Slack per channel: every channel is a
    plain, untagged public one unless a test sets `rfc_tags.TEST_CHANNELS[id]` to a
    channel object (with "topic"/"purpose") or to an exception for an unreadable one."""
    from agent import rfc_tags

    channels: dict = {}

    def fake_info(channel_id):
        found = channels.get(channel_id, {})
        if isinstance(found, Exception):
            raise found
        return {"id": channel_id, "is_private": False, **found}

    rfc_tags._cache.clear()
    monkeypatch.setattr(rfc_tags, "_info", fake_info)
    monkeypatch.setattr(rfc_tags, "TEST_CHANNELS", channels, raising=False)
    monkeypatch.setattr(rfc_tags, "JOIN_GRACE_SECONDS", 0)
    monkeypatch.setattr(rfc_tags, "MENTION_JOIN_WAIT_SECONDS", 0)
    monkeypatch.setattr(rfc_tags, "_joined_at", {})
    yield
    rfc_tags._cache.clear()


@pytest.fixture(autouse=True)
def _fresh_mention_claims():
    """Mentions are answered once per message (agent.mention_ids), and tests reuse
    the same message timestamps."""
    from agent import mention_ids

    mention_ids._claimed.clear()
    yield
    mention_ids._claimed.clear()


@pytest.fixture(autouse=True)
def _no_leftover_keepalive():
    """A keepalive countdown a test armed holds that thread's sandbox open
    (sandbox_helpers.held_open), and tests reuse the same thread ids."""
    yield
    from agent import sandbox_keepalive

    with sandbox_keepalive._lock:
        for timer in sandbox_keepalive._timers.values():
            timer.cancel()
        sandbox_keepalive._timers.clear()
        sandbox_keepalive._held_until.clear()


@pytest.fixture(autouse=True)
def _no_private_hooks(monkeypatch):
    """A deployment's own private_hooks.py (listeners/events/shared.py) never runs in a
    test: handler tests would hand it their made-up messages."""
    from listeners.events import shared

    monkeypatch.setattr(shared, "_private_hooks", False)


@pytest.fixture(autouse=True)
def _isolated_fallback_cache(tmp_path, monkeypatch):
    """Provider tests, the fallback chain, and image generation all write the
    fallback cache as a side effect — never let a test touch the real
    fallback_cache.json in the working directory."""
    monkeypatch.setattr(fallback_cache, "FALLBACK_CACHE_FILE", str(tmp_path / "fallback_cache.json"))


@pytest.fixture(autouse=True)
def _no_real_jev(request, monkeypatch):
    """Every turn starts a Jev tool-preload request, and the background
    provider refresh probes Jev — with an HCAI key in the environment those
    would hit the real API from unrelated tests. No Jev is configured unless a
    test (tests/test_tool_preload.py) sets one up itself."""
    if request.module.__name__.endswith("test_tool_preload"):
        return
    monkeypatch.setattr(provider_config, "build_jev_provider_order", lambda: [])


@pytest.fixture(autouse=True)
def _isolated_feedback_store(tmp_path, monkeypatch):
    """Feedback button/modal handlers store ratings as a side effect — keep
    them out of the real feedback.json."""
    monkeypatch.setattr(feedback_store, "FEEDBACK_FILE", str(tmp_path / "feedback.json"))


@pytest.fixture(autouse=True)
def _isolated_web_conversations(tmp_path, monkeypatch):
    """Turn and restart handling log web conversation events as a side effect —
    keep them out of the real web_conversations/ directory."""
    from web import conversation_log

    monkeypatch.setattr(conversation_log, "STORE_DIR", str(tmp_path / "web_conversations"))


@pytest.fixture
def isolated_config(tmp_path):
    def _write(data: dict):
        path = tmp_path / "providers.json"
        path.write_text(json.dumps(data))
        provider_config._load_config(str(path))
        return path

    yield _write
    provider_config._reset()


@pytest.fixture(autouse=True)
def _isolated_web_log(monkeypatch, tmp_path):
    """The web UI's conversation log (web.conversation_log) writes under tmp_path, with
    no sequence numbers, subscribers or resuming ids left over from another test."""
    from web import conversation_log as log
    monkeypatch.setattr(log, "STORE_DIR", str(tmp_path / "web_conversations"))
    log._last_seq.clear()
    log.set_resuming_conversation_ids(set())
    with log._subscribers_guard:
        log._subscribers.clear()


@pytest.fixture(autouse=True)
def _e2b_key(monkeypatch):
    """A sandbox key, so sandbox tools get past their "no E2B key" check (the sandbox
    itself is always faked); a test about a missing key deletes it."""
    monkeypatch.setenv("E2B_API_KEY", "e2b-test")


@pytest.fixture(autouse=True)
def _isolated_usage_tips(tmp_path, monkeypatch):
    """Replies carry a usage tip (agent.usage_tips) read from the person's prefs and the
    feature guide canvas's state; neither may touch the real files."""
    from agent import feature_guide_canvas, usage_tips, user_prefs
    monkeypatch.setattr(user_prefs, "PREFS_FILE", str(tmp_path / "user_prefs.json"))
    monkeypatch.setattr(feature_guide_canvas, "STATE_FILE", str(tmp_path / "feature_guide_canvas.json"))
    monkeypatch.setattr(feature_guide_canvas, "_last_started", 0.0)
    usage_tips.forget()
