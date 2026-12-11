"""agent.hcai_status — the HCAI /up balance check + per-thread warning."""

import time
from unittest.mock import Mock

import pytest

from agent import hcai_status


@pytest.fixture(autouse=True)
def _clear_state(monkeypatch):
    hcai_status._last_warned.clear()
    monkeypatch.setattr("agent.fallback_cache.get_dead_families", lambda: {})
    yield
    hcai_status._last_warned.clear()


def _resp(json_body, status_code=200):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = json_body
    return resp


def test_fetch_status_returns_parsed_json(monkeypatch):
    monkeypatch.setattr(
        hcai_status.requests, "get",
        lambda url, timeout: _resp({"status": "up", "balanceRemaining": 5.0}),
    )
    result = hcai_status.fetch_status()
    assert result == {"status": "up", "balanceRemaining": 5.0}


def test_fetch_status_returns_none_on_request_exception(monkeypatch):
    def _raise(url, timeout):
        raise ConnectionError("boom")
    monkeypatch.setattr(hcai_status.requests, "get", _raise)
    assert hcai_status.fetch_status() is None


def test_fetch_status_reads_the_body_even_on_a_503(monkeypatch):
    """Confirmed live: the endpoint itself responds with HTTP 503 whenever
    status is "down" — the JSON body (with the real balanceRemaining) is
    still there and must be read, not discarded as a failed request. This
    was the actual bug: raise_for_status() threw the body away on exactly
    the response this check exists to catch."""
    monkeypatch.setattr(
        hcai_status.requests, "get",
        lambda url, timeout: _resp({"status": "down", "balanceRemaining": -0.27}, status_code=503),
    )
    result = hcai_status.fetch_status()
    assert result == {"status": "down", "balanceRemaining": -0.27}


def test_fetch_status_returns_none_for_non_dict_body(monkeypatch):
    monkeypatch.setattr(hcai_status.requests, "get", lambda url, timeout: _resp([1, 2, 3]))
    assert hcai_status.fetch_status() is None


def test_fetch_status_returns_none_when_body_is_not_json(monkeypatch):
    resp = Mock()
    resp.status_code = 503
    resp.json.side_effect = ValueError("not json")
    monkeypatch.setattr(hcai_status.requests, "get", lambda url, timeout: resp)
    assert hcai_status.fetch_status() is None


def test_warn_low_balance_posts_when_balance_below_threshold(monkeypatch):
    monkeypatch.setattr(
        hcai_status, "fetch_status", lambda: {"status": "down", "balanceRemaining": -0.27},
    )
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1")
    client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts="1.1", text=hcai_status.WARNING_TEXT,
    )


def test_warn_low_balance_coerces_empty_thread_ts_to_none(monkeypatch):
    """thread_ts="" is a code channel's channel-level conversation (see
    agent.code_channel_store) — must post at channel level, not thread under ""."""
    monkeypatch.setattr(
        hcai_status, "fetch_status", lambda: {"balanceRemaining": 0.0},
    )
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "")
    client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts=None, text=hcai_status.WARNING_TEXT,
    )


def test_warn_low_balance_does_nothing_when_balance_is_healthy(monkeypatch):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": 5.0})
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1")
    client.chat_postMessage.assert_not_called()


def test_warn_low_balance_does_nothing_when_status_check_fails(monkeypatch):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: None)
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1")
    client.chat_postMessage.assert_not_called()


def test_warn_low_balance_does_nothing_when_balance_field_missing_or_wrong_type(monkeypatch):
    client = Mock()
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"status": "down"})
    hcai_status._warn_low_balance(client, "C1", "1.1")
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": "not a number"})
    hcai_status._warn_low_balance(client, "C1", "1.1")
    client.chat_postMessage.assert_not_called()


def test_warn_low_balance_does_not_repost_within_the_cooldown(monkeypatch):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": -1})
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1")
    hcai_status._warn_low_balance(client, "C1", "1.1")
    assert client.chat_postMessage.call_count == 1


def test_every_turn_is_warned_while_hcai_is_down(monkeypatch):
    """A turn without the notice reads as HCAI being back, so each turn gets one."""
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": -1})
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1", turn_started_at=100.0)
    hcai_status._warn_low_balance(client, "C1", "1.1", turn_started_at=200.0)
    assert client.chat_postMessage.call_count == 2


def test_one_turn_is_warned_once_whichever_check_finds_it(monkeypatch):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": -1})
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1", turn_started_at=100.0)
    deps = Mock(channel_id="C1", thread_ts="1.1", run_started_at=100.0)
    monkeypatch.setattr(hcai_status, "_outage_text", lambda reason: hcai_status.WARNING_TEXT)
    hcai_status.warn_hcai_outage(deps, "insufficient credits")
    assert client.chat_postMessage.call_count == 1
    deps.get_surface.return_value.post_text.assert_not_called()


def test_warn_low_balance_swallows_post_failure(monkeypatch):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": -1})
    client = Mock()
    client.chat_postMessage.side_effect = Exception("slack down too")
    # Must not raise.
    hcai_status._warn_low_balance(client, "C1", "1.1")


def test_check_and_warn_async_runs_on_a_background_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(
        hcai_status, "_warn_low_balance",
        lambda client, channel_id, thread_ts, turn_started_at: calls.append((client, channel_id, thread_ts)),
    )
    client = Mock()
    hcai_status.check_and_warn_async(client, "C1", "1.1", 100.0)
    # Give the daemon thread a moment to run.
    for _ in range(50):
        if calls:
            break
        time.sleep(0.02)
    assert calls == [(client, "C1", "1.1")]


@pytest.mark.parametrize("reason,text", [
    ('raw HTTP 429 body: The request would exceed the "OpenRouter top-up wait" spending limit',
     hcai_status.CREDITS_WARNING_TEXT),
    ("Error code: 429 - Daily spending limit of $3 reached.", hcai_status.CREDITS_WARNING_TEXT),
    ("status_code: 402, body: Insufficient credits", hcai_status.WARNING_TEXT),
    ("connection reset", None),
])
def test_turn_start_warns_while_hcai_is_marked_out(monkeypatch, reason, text):
    monkeypatch.setattr(hcai_status, "fetch_status", lambda: {"balanceRemaining": 5.0})
    monkeypatch.setattr("agent.fallback_cache.get_dead_families", lambda: {"hcai": reason})
    client = Mock()
    hcai_status._warn_low_balance(client, "C1", "1.1")
    if text:
        client.chat_postMessage.assert_called_once_with(channel="C1", thread_ts="1.1", text=text)
    else:
        client.chat_postMessage.assert_not_called()


def test_hcai_running_out_mid_turn_warns_the_thread_once():
    surface = Mock()
    deps = Mock(channel_id="C1", thread_ts="1.1")
    deps.get_surface.return_value = surface
    hcai_status.warn_hcai_outage(deps, "Daily spending limit of $3 reached.")
    hcai_status.warn_hcai_outage(deps, "Daily spending limit of $3 reached.")  # e.g. a parallel subagent
    surface.post_text.assert_called_once_with(hcai_status.CREDITS_WARNING_TEXT)
