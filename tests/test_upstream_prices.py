"""agent.upstream_prices: OpenRouter upstreams that charge more for a cached prompt token
than an uncached one are left out of routing."""

import threading

import httpx

from agent import upstream_prices

_REAL_FETCH = upstream_prices._fetch  # conftest swaps it out for every test


def _endpoint(tag, prompt, cached):
    return {"tag": tag, "provider_name": tag.split("/")[0].title(),
            "pricing": {"prompt": prompt, "completion": "0.0000003", "input_cache_read": cached}}


def test_only_endpoints_charging_more_for_cache_hits_are_picked():
    endpoints = [
        _endpoint("ornn/fp8", "0.00000001", "0.00000009"),        # cached 9x the prompt price
        _endpoint("ornn/fp4", "0.00000002", "0.000000001"),       # same provider, sane: kept
        _endpoint("relace/prime", "0.00000002", "0.000000014"),
        _endpoint("fireworks/spot", "0.0000000375", "0"),
        _endpoint("free/one", "0", "0"),                          # a free model isn't excluded
        {"tag": "noprice/x", "pricing": {}},
        {"tag": "junk/x", "pricing": {"prompt": "n/a", "input_cache_read": "1"}},
    ]
    assert upstream_prices.costly_cache_tags(endpoints) == ["ornn/fp8"]


def test_openrouter_names_map_to_the_slug():
    assert upstream_prices.openrouter_slug("openrouter:z-ai/glm-5.3:free") == "z-ai/glm-5.3:free"
    assert upstream_prices.openrouter_slug("deepseek/deepseek-v4.1-flash-1214") == "deepseek/deepseek-v4.1-flash-1214"


def test_the_list_is_read_from_openrouter_once_and_reused(monkeypatch):
    monkeypatch.setattr(upstream_prices, "_fetch", _REAL_FETCH)  # against a fake OpenRouter
    asked = []

    def fake_get(url, timeout):
        asked.append(url)
        return httpx.Response(200, json={"data": {"endpoints": [_endpoint("ornn/fp8", "0.00000001", "0.00000009")]}},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(upstream_prices.httpx, "get", fake_get)
    assert upstream_prices.ignored_upstreams("deepseek/deepseek-v4.1-flash-1214") == ["ornn/fp8"]
    assert upstream_prices.ignored_upstreams("deepseek/deepseek-v4.1-flash-1214") == ["ornn/fp8"]
    assert asked == ["https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1214/endpoints"]


def test_a_stale_list_is_used_while_it_refreshes_in_the_background(monkeypatch):
    upstream_prices._cache["m"] = (0.0, ["old/x"])
    refreshed = threading.Event()

    def fetch(slug, timeout):
        refreshed.set()
        return ["new/y"]

    monkeypatch.setattr(upstream_prices, "_fetch", fetch)
    assert upstream_prices.ignored_upstreams("m") == ["old/x"]
    assert refreshed.wait(2)
    for _ in range(100):
        if upstream_prices._cache["m"][1] == ["new/y"]:
            break
        threading.Event().wait(0.01)
    assert upstream_prices.ignored_upstreams("m") == ["new/y"]


def test_when_openrouter_cant_be_reached_nothing_is_ignored_and_it_retries_soon(monkeypatch):
    calls = []

    def fetch(slug, timeout):
        calls.append(slug)
        return None

    monkeypatch.setattr(upstream_prices, "_fetch", fetch)
    assert upstream_prices.ignored_upstreams("m") == []
    assert upstream_prices.ignored_upstreams("m") == []  # not asked again straight away
    assert calls == ["m"]
    fetched_at, _ = upstream_prices._cache["m"]
    monkeypatch.setattr(upstream_prices.time, "time",
                        lambda: fetched_at + upstream_prices.REFRESH_SECONDS + 1)
    upstream_prices.ignored_upstreams("m")
    for _ in range(100):
        if len(calls) == 2:
            break
        threading.Event().wait(0.01)
    assert len(calls) == 2
