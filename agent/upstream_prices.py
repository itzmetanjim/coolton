"""Upstreams to keep an OpenRouter-routed model off: the ones that charge more for a cached
prompt token than for an uncached one.

A coolton turn is mostly cache hits, and OpenRouter routes by uncached price and then
sticks to the upstream that holds the cache, so such an upstream can win the routing
with a teaser prompt price and bill a whole thread at its cache price (one listed
DeepSeek V4.1 Flash 1214 at $0.01/M uncached, $0.09/M cached, 2026-12-25).

Prices come from OpenRouter's public endpoints list (no key) and are kept for
REFRESH_SECONDS; a stale list is still used while a background refresh runs, and a
model never looked up waits at most FETCH_TIMEOUT_SECONDS once.
"""

import logging
import threading
import time

import httpx

logger = logging.getLogger(__name__)

ENDPOINTS_URL = "https://openrouter.ai/api/v1/models/{slug}/endpoints"
REFRESH_SECONDS = 6 * 3600
FETCH_TIMEOUT_SECONDS = 3.0
RETRY_SECONDS = 300  # after a failed lookup

_lock = threading.Lock()
_cache: dict[str, tuple[float, list[str]]] = {}  # slug -> (fetched_at, tags to ignore)
_refreshing: set[str] = set()


def _now() -> float:
    return time.time()


def openrouter_slug(model_name: str) -> str:
    """The OpenRouter model slug behind a chain entry's model name."""
    return model_name.split(":", 1)[1] if model_name.startswith("openrouter:") else model_name


def costly_cache_tags(endpoints: list[dict]) -> list[str]:
    """Tags (e.g. "ornn/fp8") of the endpoints whose cached prompt price is above their
    uncached one. OpenRouter's `ignore` takes these, so a provider's other endpoints stay."""
    tags = []
    for endpoint in endpoints:
        pricing = endpoint.get("pricing") or {}
        try:
            prompt = float(pricing.get("prompt") or 0)
            cached = float(pricing.get("input_cache_read") or 0)
        except (TypeError, ValueError):
            continue
        tag = endpoint.get("tag") or endpoint.get("provider_name")
        if tag and cached > prompt:
            tags.append(tag)
    return sorted(set(tags))


def _fetch(slug: str, timeout: float) -> list[str] | None:
    try:
        response = httpx.get(ENDPOINTS_URL.format(slug=slug), timeout=timeout)
        response.raise_for_status()
        endpoints = (response.json().get("data") or {}).get("endpoints") or []
    except Exception as e:
        logger.info("Upstream prices for %s unavailable: %s", slug, e)
        return None
    tags = costly_cache_tags(endpoints)
    if tags:
        logger.info("Keeping %s off upstreams that charge more for cached prompts: %s", slug, ", ".join(tags))
    return tags


def _store(slug: str, tags: list[str] | None) -> None:
    with _lock:
        _refreshing.discard(slug)
        if tags is not None:
            _cache[slug] = (_now(), tags)
        else:  # keep the last good list (or none) and try again in RETRY_SECONDS
            _cache[slug] = (_now() - REFRESH_SECONDS + RETRY_SECONDS, _cache.get(slug, (0.0, []))[1])


def _refresh_in_background(slug: str) -> None:
    _store(slug, _fetch(slug, timeout=15.0))


def ignored_upstreams(model_name: str) -> list[str]:
    """The upstream tags to send as OpenRouter's provider.ignore for this model."""
    slug = openrouter_slug(model_name)
    with _lock:
        cached = _cache.get(slug)
        stale = cached is None or _now() - cached[0] > REFRESH_SECONDS
        start = stale and slug not in _refreshing
        if start:
            _refreshing.add(slug)
    if cached is None:
        if not start:
            return []  # another call is fetching it right now
        tags = _fetch(slug, timeout=FETCH_TIMEOUT_SECONDS)
        _store(slug, tags)
        return tags or []
    if start:
        threading.Thread(target=_refresh_in_background, args=(slug,), daemon=True).start()
    return cached[1]
