import time
import logging
import threading
from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

FALLBACK_CACHE_FILE = "fallback_cache.json"

# agent.scheduler runs refresh_fallback_cache() (agent/provider_probe.py) every
# REFRESH_INTERVAL_SECONDS, proactively re-testing every provider and rewriting
# working/dead in one pass — see refresh_from_results(). Under normal operation
# an entry's timestamp is therefore never more than one refresh cycle old.
# WORKING_TTL_SECONDS/DEAD_TTL_SECONDS are a safety net, not the primary
# expiry mechanism: they're wider than the refresh interval so a refresh
# cycle that's still running (up to ~a minute for a full provider list) never
# makes the previous cycle's still-valid data look expired mid-refresh. If
# the background job stops running entirely (e.g. APScheduler not started),
# entries still eventually age out here rather than being trusted forever.
REFRESH_INTERVAL_SECONDS = 1800
_TTL_GRACE_SECONDS = 300
WORKING_TTL_SECONDS = REFRESH_INTERVAL_SECONDS + _TTL_GRACE_SECONDS
DEAD_TTL_SECONDS = REFRESH_INTERVAL_SECONDS + _TTL_GRACE_SECONDS

_cache_lock = threading.Lock()


def _load_cache():
    return load_json(FALLBACK_CACHE_FILE)


def _save_cache(cache):
    save_json(FALLBACK_CACHE_FILE, cache, indent=None)


def get_working_provider() -> str | None:
    """Global last-known-good provider (shared across all users)."""
    with _cache_lock:
        cache = _load_cache()
        entry = cache.get("working")
        if entry and time.time() - entry["timestamp"] < WORKING_TTL_SECONDS:
            return entry["provider"]
    return None


def set_working_provider(provider_name: str):
    """Record a provider that just succeeded. Global + clears any dead mark."""
    with _cache_lock:
        cache = _load_cache()
        cache["working"] = {"provider": provider_name, "timestamp": time.time()}
        _clear_dead_marks(cache, provider_name)
        _save_cache(cache)
    logger.info(f"Fallback cache: working provider -> {provider_name}")


def mark_alive(provider_name: str) -> None:
    """A provider just worked (a forced [!WITH:tag] run, a provider test):
    clear its dead mark, and its family's, without making it the preferred
    `working` provider — that stays reserved for the normal fallback order,
    so one forced run of a low-priority model doesn't reorder everyone else's."""
    with _cache_lock:
        cache = _load_cache()
        cleared = _clear_dead_marks(cache, provider_name)
        if cleared:
            _save_cache(cache)
    if cleared:
        logger.info(f"Fallback cache: {provider_name} succeeded, cleared dead mark(s): {', '.join(cleared)}")


def _clear_dead_marks(cache: dict, provider_name: str) -> list[str]:
    """Drop `provider_name`'s dead mark and its family's from `cache` in
    place — one model of a family working proves the family-wide outage
    (e.g. a shared account's spending cap) is over. Returns what was cleared."""
    from agent.provider_config import provider_family

    cleared = []
    if cache.setdefault("dead", {}).pop(provider_name, None) is not None:
        cleared.append(provider_name)
    family = provider_family(provider_name)
    if cache.setdefault("dead_families", {}).pop(family, None) is not None:
        cleared.append(f"family '{family}'")
    return cleared


# Errors that mean one API key's account is out, not just one model: every model called
# with that key fails the same way until it's topped up, so the provider switches to its
# next key (agent.provider_config.on_outage), or is skipped as a whole when it has none.
# From HCAI's own code (github.com/hackclub/ai): its per-account daily spending limit
# (429 "Daily spending limit of $N reached"), the account's OpenRouter key hitting its
# limit ("Key limit exceeded", or OpenRouter's "would exceed the ... spending limit"),
# and a banned, unverified or unknown account (403/401).
KEY_OUTAGE_MARKERS = (
    "spending limit",
    "key limit exceeded",
    "credit limit",
    "banned from using this service",
    "identity verification required",
    "authentication failed",
    "authentication required",
    "invalid api key",
    "invalid_api_key",
)
# Errors that mean the provider itself is out for every key: for HCAI, OpenRouter's 402
# "Insufficient credits" on HCAI's own account (HCAI is down for everyone).
PROVIDER_OUTAGE_MARKERS = (
    "insufficient credit",
    "out of credits",
    "payment required",
    "status_code: 402",
)


def outage_kind(error_text: str) -> str | None:
    """"provider" (the provider is out for every key), "key" (this key's account is
    out), or None for any other error. A key's own limit wins over its status code:
    HCAI answers a key's spending limit with a 402 too ("Spending limit reached"), and
    the provider's other keys still work then."""
    text = (error_text or "").lower()
    if any(m in text for m in KEY_OUTAGE_MARKERS):
        return "key"
    if any(m in text for m in PROVIDER_OUTAGE_MARKERS):
        return "provider"
    return None


def is_rate_limited(error_text: str) -> bool:
    """A 429 that isn't an account running out (outage_kind): the model is busy right
    now (free OpenRouter models are, often), not down."""
    text = (error_text or "").lower()
    return ("status_code: 429" in text or "rate-limited" in text or "rate limit" in text) and outage_kind(text) is None


def mark_key_out(env_var: str, reason: str) -> None:
    """Mark the API key in `env_var` out (no credits, a spending limit, banned...) for
    DEAD_TTL_SECONDS, so its provider uses its next key (agent.provider_config)."""
    with _cache_lock:
        cache = _load_cache()
        cache.setdefault("out_keys", {})[env_var] = {"since": time.time(), "reason": reason[:300]}
        _save_cache(cache)
    logger.warning(f"Fallback cache: marked API key {env_var} out ({reason[:120]})")


def get_out_keys() -> dict:
    """API key env vars currently marked out, env var -> reason."""
    with _cache_lock:
        cache = _load_cache()
        now = time.time()
        return {
            name: info.get("reason", "out")
            for name, info in cache.get("out_keys", {}).items()
            if now - info.get("since", 0) < DEAD_TTL_SECONDS
        }


def get_dead_providers() -> dict:
    """Providers currently in cooldown after a hard failure, name -> reason."""
    with _cache_lock:
        cache = _load_cache()
        dead = cache.get("dead", {})
        now = time.time()
        return {
            name: info.get("reason", "failed")
            for name, info in dead.items()
            if now - info.get("since", 0) < DEAD_TTL_SECONDS
        }


def mark_dead(provider_name: str, reason: str):
    """Mark a provider dead for DEAD_TTL_SECONDS so future turns skip it."""
    with _cache_lock:
        cache = _load_cache()
        cache.setdefault("dead", {})[provider_name] = {
            "since": time.time(),
            "reason": reason[:300],
        }
        working = cache.get("working")
        if working and working["provider"] == provider_name:
            cache.pop("working", None)
        _save_cache(cache)
    logger.warning(f"Fallback cache: marked {provider_name} dead ({reason[:120]})")


def _in_family(provider_name: str, family: str) -> bool:
    return provider_name == family or provider_name.startswith(f"{family}_")


def mark_family_dead(family: str, reason: str) -> None:
    """Mark an entire provider family (e.g. every HCAI model, chat AND
    image) dead for DEAD_TTL_SECONDS — for an outage that isn't per-model,
    like HCAI's one shared account hitting its daily spending cap. One model
    failing that way says nothing about just that model: every other model
    routed through the same account/key is equally broken until the cap
    resets, so marking a single generated name (e.g. "hcai_2") dead would
    just burn time working through the rest of that provider's models one at
    a time before ever reaching a real alternative.
    """
    with _cache_lock:
        cache = _load_cache()
        cache.setdefault("dead_families", {})[family] = {
            "since": time.time(),
            "reason": reason[:300],
        }
        working = cache.get("working")
        if working and _in_family(working["provider"], family):
            cache.pop("working", None)
        _save_cache(cache)
    logger.warning(f"Fallback cache: marked entire '{family}' family dead ({reason[:120]})")


def get_dead_families() -> dict:
    """Provider families currently in cooldown, family -> reason."""
    with _cache_lock:
        cache = _load_cache()
        dead = cache.get("dead_families", {})
        now = time.time()
        return {
            name: info.get("reason", "failed")
            for name, info in dead.items()
            if now - info.get("since", 0) < DEAD_TTL_SECONDS
        }


def refresh_from_results(results: list[tuple[str, bool | None]], reason: str = "background refresh probe failed") -> None:
    """Atomically rewrite working/dead from a full-chain background probe.

    `results` is (provider_name, ok) pairs in fallback-priority order, as
    produced by agent.provider_probe.refresh_fallback_cache. The first ok=True
    entry becomes the cached `working` provider; every ok=True entry has its
    dead marks (its own and its family's) cleared; every ok=False entry gets a
    fresh `dead` mark. ok=None is a provider that's up but busy (only rate-limited,
    is_rate_limited): its dead marks are cleared so turns still try it, but it isn't
    the working one. A provider not present in `results` (e.g. BYOK, or one
    with no key configured) is left untouched — this function only updates
    entries it actually just tested.
    """
    now = time.time()
    with _cache_lock:
        cache = _load_cache()
        working_provider = next((name for name, ok in results if ok is True), None)
        if working_provider:
            cache["working"] = {"provider": working_provider, "timestamp": now}
        else:
            cache.pop("working", None)

        dead = cache.setdefault("dead", {})
        for name, ok in results:
            if ok is not False:
                _clear_dead_marks(cache, name)
            else:
                dead[name] = {"since": now, "reason": reason}

        cache["last_refreshed_at"] = now
        _save_cache(cache)
    logger.info(
        f"Fallback cache: background refresh complete ({len(results)} provider(s) tested, "
        f"working={working_provider})"
    )


def clear_cache():
    """Clear the whole fallback cache (working provider + dead marks)."""
    with _cache_lock:
        _save_cache({})
    logger.info("Fallback cache cleared (global)")
