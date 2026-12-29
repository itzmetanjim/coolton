"""JSON-driven provider/model configuration.

Reads providers.json from the repo root and exposes helpers for:
- Building the provider fallback order
- Building the vision provider chain
- Setting env vars for a provider
- Resolving display names
- Getting the first viable model string
"""

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_JSON_PATH = Path(__file__).resolve().parent.parent / "providers.json"
_providers: dict[str, Any] | None = None


def _load() -> dict[str, Any]:
    global _providers
    if _providers is None:
        _providers = json.loads(_JSON_PATH.read_text())
    return _providers


def _load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load config from a specific path (for testing)."""
    global _providers
    p = Path(path) if path else _JSON_PATH
    _providers = json.loads(p.read_text())
    return _providers


def _reset():
    """Reset cached config (for testing)."""
    global _providers
    _providers = None


def _get_providers() -> list[dict]:
    return _load()["providers"]


def _get_models() -> list[dict]:
    return _load()["models"]


def _is_chat_model(entry: dict) -> bool:
    """True unless the model entry declares a non-"chat" `kind` (currently
    only "image" — see the HCAI image-gen models and build_image_provider_order
    below). Every helper here that picks a model for the ordinary
    chat/tool-calling pipeline (the fallback order, `[!WITH:tag]` validation,
    context-window sizing) must filter through this, or an image-only model
    (which can't hold a normal conversation at all) could get selected as a
    turn's actual chat model the moment its provider's env var happens to be
    set — kind defaults to "chat" so every model declared before this field
    existed is unaffected."""
    return entry.get("kind", "chat") == "chat"


def _matches_tag(entry: dict, tag: str | None) -> bool:
    """Whether a model serves a turn asking for `tag` (None: the normal chain).

    A `tag_only` model stays out of the chain and answers only to its first tag, so
    `[!WITH:its-first-tag]` reaches it but a shared tag like `[!WITH:vision]` doesn't.
    """
    tags = entry.get("tags") or []
    if entry.get("tag_only"):
        return bool(tags) and tag == tags[0]
    return not tag or tag in tags


def _may_use(entry: dict, user_id: str | None) -> bool:
    """An `owner_only` model is for coolton's admins alone (agent.admin_alerts)."""
    if not entry.get("owner_only"):
        return True
    from agent.admin_alerts import is_admin

    return is_admin(user_id)


def get_all_tags(user_id: str | None = None) -> list[str]:
    """All distinct model tags `user_id` can pick, sorted.

    Chat models only (see _is_chat_model) — an image-gen tag like
    "image-high" is not a valid `[!WITH:tag]` target (that directive picks
    the turn's chat model), so it must not appear as a "known tag" there.
    """
    tags: set[str] = set()
    for m in _get_models():
        if not _is_chat_model(m) or not _may_use(m, user_id):
            continue
        model_tags = m.get("tags") or []
        tags.update(model_tags[:1] if m.get("tag_only") else model_tags)
    return sorted(tags)


def get_min_context_window(tag: str | None = None, default: int = 128_000) -> int:
    """Smallest declared `context_window` among models actually reachable for
    this turn's provider fallback chain — same tag + env-var-present
    filtering as build_provider_order, so a size derived from this always
    fits whichever provider in the chain ends up serving the turn.

    BYOK is deliberately excluded: a user's own endpoint is an unknown
    quantity with no declared context_window. `default` is a conservative
    floor used when nothing reachable declares one (missing data, or no
    provider env vars set at all, e.g. in tests).
    """
    pmap = _provider_map()
    windows: list[int] = []
    for model_entry in _get_models():
        if not _is_chat_model(model_entry) or not _may_use(model_entry, None):
            continue
        if not _matches_tag(model_entry, tag):
            continue
        pconf = pmap.get(model_entry["provider"])
        if not pconf:
            continue
        if not provider_api_key(pconf):
            continue
        window = model_entry.get("context_window")
        if window:
            windows.append(window)
    return min(windows) if windows else default


def is_vision_model(model_name: str) -> bool:
    """True if `model_name` matches a model tagged "vision" in providers.json.

    `model_name` is expected in the form pydantic_ai's `RunContext.model.model_name`
    reports it: for HCAI-style models (built directly as an OpenAIChatModel) that's
    the raw `providers.json` "model" string; for provider-prefixed string models
    (e.g. "anthropic:claude-sonnet-4-6") pydantic_ai strips the "anthropic:" prefix
    before exposing model_name, so both forms are checked here.

    BYOK/unknown models (not present in providers.json at all) are treated as
    non-vision — same conservative default as get_min_context_window's BYOK
    exclusion: better to block a tool that needs real pixels than guess.
    """
    if not model_name:
        return False
    m = model_name.lower()
    for entry in _get_models():
        if "vision" not in (entry.get("tags") or []):
            continue
        raw = entry["model"].lower()
        if m == raw or m == raw.split(":", 1)[-1]:
            return True
    return False


_TAG_DIRECTIVE_RE = re.compile(r"(\\)?\[!WITH:([^\]]*)\]")


def extract_tag_directive(text: str, user_id: str | None = None) -> tuple[str, str | None, str | None]:
    """Parse a `[!WITH:tag]` directive out of `text`, forcing the provider
    fallback chain to only try models carrying that tag for the turn.

    A backslash immediately before the directive escapes it: only the
    backslash is stripped, the bracket text is left in place for the model to
    see literally, and no filter is applied.

    Returns (cleaned_text, tag, error):
    - `tag` is the matched tag (lowercased), or None if no live directive was
      found.
    - `error` is a ready-to-send message if a live directive named an unknown
      tag. When set, the caller should not proceed with the turn — nothing
      else about `cleaned_text`/`tag` is meaningful in that case.
    """
    found_tag: str | None = None
    invalid_tag: str | None = None
    known_tags = get_all_tags(user_id)

    def _sub(match: re.Match) -> str:
        nonlocal found_tag, invalid_tag
        escaped, raw_tag = match.group(1), match.group(2).strip()
        if escaped:
            return match.group(0)[1:]  # drop only the leading backslash
        if found_tag is None and invalid_tag is None:
            if raw_tag.lower() in known_tags:
                found_tag = raw_tag.lower()
            else:
                invalid_tag = raw_tag
        return ""

    cleaned = _TAG_DIRECTIVE_RE.sub(_sub, text)

    if invalid_tag is not None:
        available = ", ".join(f"`{t}`" for t in known_tags) or "(none configured)"
        error = (
            f"Invalid tag `{invalid_tag}`. Current tags are: {available}. "
            f"Use a backslash before it (like `\\[!WITH:{invalid_tag}]`) to send it literally instead."
        )
        return cleaned, None, error

    return cleaned, found_tag, None


def provider_family(provider_name: str) -> str:
    """The provider id encoded in a generated fallback-chain name (see
    _make_provider_name): "hcai_2" -> "hcai", "hcai" -> "hcai", "byok" ->
    "byok". Lets a caller recognize a family-wide outage (e.g. HCAI's whole
    account hitting its daily spending cap) no matter which of its several
    tagged models happened to be the one that surfaced it.
    """
    return re.sub(r"_\d+$", "", provider_name)


def _configured_keys(pconf: dict) -> list[tuple[str, str]]:
    """(env var, key) for each of the provider's API keys that is set: its
    api_key_env_var_name, then any fallback_api_key_env_var_names, in order."""
    names = [pconf.get("api_key_env_var_name"), *(pconf.get("fallback_api_key_env_var_names") or [])]
    return [(name, os.environ[name]) for name in names if name and os.environ.get(name)]


def provider_api_key(pconf: dict) -> str | None:
    """The API key to call this provider with: its first key not marked out of credits
    (agent.fallback_cache.mark_key_out), or its first key if they all are (the provider
    is skipped as dead then anyway, see on_outage). None if it has no key set."""
    from agent.fallback_cache import get_out_keys

    keys = _configured_keys(pconf)
    if not keys:
        return None
    out = get_out_keys() if len(keys) > 1 else {}
    return next((key for name, key in keys if name not in out), keys[0][1])


def on_outage(provider_id: str, api_key: str, error_text: str, reason: str = "") -> tuple[str | None, str | None]:
    """Handle a failed call to `provider_id` made with `api_key`
    (agent.fallback_cache.outage_kind):

    - ("next_key", key): that key's account is out (no credits, a spending limit,
      banned...), so it's marked out, and the provider has this other key to use instead.
    - ("provider_out", None): the provider is out for every key, or this was its last
      usable one: the whole provider family is marked dead.
    - (None, None): any other error; nothing is marked.
    """
    from agent.fallback_cache import get_out_keys, mark_family_dead, mark_key_out, outage_kind

    kind = outage_kind(error_text)
    if kind is None:
        return None, None
    reason = reason or error_text
    pconf = _provider_map().get(provider_id)
    if kind == "key" and pconf:
        keys = _configured_keys(pconf)
        failed = next((name for name, key in keys if key == api_key), None)
        if failed:
            mark_key_out(failed, reason)
        out = get_out_keys()
        usable = [key for name, key in keys if name not in out and name != failed]
        if usable:
            return "next_key", usable[0]
    mark_family_dead(provider_id, reason)
    return "provider_out", None


def _provider_map() -> dict[str, dict]:
    return {p["id"]: p for p in _get_providers()}


def _make_provider_name(provider_id: str, model_index: int) -> str:
    """Generate a unique name for each (provider, model) entry.

    Scoped to chat models only (see _is_chat_model) — this name is what
    agent.fallback_cache keys a dead provider under, and it must only ever
    count/index the entries build_provider_order (its one caller) actually
    considers. A kind=="image" entry sharing the same provider id must never
    shift a chat model's generated name (e.g. plain "hcai" silently becoming
    "hcai_0" the moment an unrelated image model is added for that provider).
    """
    count = sum(1 for m in _get_models() if m["provider"] == provider_id and _is_chat_model(m))
    if count <= 1:
        return provider_id
    idx = 0
    for i, m in enumerate(_get_models()):
        if m["provider"] == provider_id and _is_chat_model(m):
            if i == model_index:
                return f"{provider_id}_{idx}"
            idx += 1
    return f"{provider_id}_{model_index}"


def build_provider_order(user_id: str | None = None, tag: str | None = None) -> list[tuple[str, dict]]:
    """Build the provider fallback order from JSON config.

    Returns list of (provider_name, config_dict) pairs. BYOK is always prepended when a user endpoint
    exists. Entries whose env var is unset are skipped.

    `tag`, when given, restricts the order to only models tagged with it
    (see extract_tag_directive) — BYOK is excluded in that case since a
    user's own endpoint carries no tag classification.
    """
    from agent.agent import get_user_text_endpoint

    provider_order: list[tuple[str, dict]] = []

    # BYOK
    if user_id and not tag:
        user_endpoint = get_user_text_endpoint(user_id)
        if user_endpoint:
            provider_order.append(("byok", user_endpoint))

    pmap = _provider_map()
    for model_idx, model_entry in enumerate(_get_models()):
        if not _is_chat_model(model_entry):
            continue
        if not _matches_tag(model_entry, tag) or not _may_use(model_entry, user_id):
            continue
        pid = model_entry["provider"]
        pconf = pmap.get(pid)
        if not pconf:
            continue

        api_key = provider_api_key(pconf)
        if not api_key:
            continue  # Provider needs its env var set

        name = _make_provider_name(pid, model_idx)
        config: dict[str, Any] = {
            "model": model_entry["model"],
            "base_url": pconf.get("api_url"),
            "api_key": api_key or "",
            "display": get_provider_display(model_entry, pmap),
            "context_window": model_entry.get("context_window"),
        }
        if model_entry.get("compact_at"):
            config["compact_at"] = model_entry["compact_at"]
        if model_entry.get("max_output_tokens"):
            config["max_output_tokens"] = model_entry["max_output_tokens"]
        if pconf.get("openrouter_routing"):
            config["openrouter_routing"] = True
        if pconf.get("api_style"):
            config["api_style"] = pconf["api_style"]
        if pconf.get("max_retries"):
            config["max_retries"] = pconf["max_retries"]
        provider_order.append((name, config))

    return provider_order


def build_vision_chain() -> list[tuple[str, str, str, str]]:
    """Build the vision provider chain for analyze_image (the OpenAI-compatible
    image-captioning fallback for non-vision-running-model turns) directly from
    the "vision" tag on providers.json's `models` — no separate hand-maintained
    list. That tag is already the single source of truth is_vision_model() (the
    computer_use gate) and the `[!WITH:vision]` fallback-chain filter both use;
    a second list here meant the same fact ("is this model vision-capable") had
    to be kept in sync by hand in two places.

    Only providers with a real `api_url` qualify — this hits models directly
    via OpenAI-compatible chat/completions (see agent/tools/vision.py), which
    plain env-var-based providers (anthropic, openai, google, groq, mistral —
    talked to through their native SDKs, not raw HTTP) can't serve.

    Returns list of (provider_label, base_url, api_key, model) tuples.
    """
    pmap = _provider_map()
    chain: list[tuple[str, str, str, str]] = []

    for entry in _get_models():
        # Serves whoever sent the image, admin or not: never an owner_only model.
        if "vision" not in (entry.get("tags") or []) or entry.get("tag_only") or not _may_use(entry, None):
            continue
        pid = entry["provider"]
        pconf = pmap.get(pid)
        if not pconf or not pconf.get("api_url"):
            continue

        api_key = provider_api_key(pconf)
        if not api_key:
            continue

        chain.append((pid, pconf["api_url"], api_key, entry["model"]))

    return chain


def build_model(model_name: str, api_key: str | None):
    """The pydantic-ai model for a "provider:model" name, using `api_key` (None: the
    provider's own env var). The key goes to the model itself, never into os.environ,
    which every concurrent turn shares: one turn's key would otherwise be used by
    another that picked a different key or provider in between."""
    from pydantic_ai.models import infer_model
    from pydantic_ai.providers import infer_provider_class

    if model_name.startswith("openrouter:"):
        from pydantic_ai.models.openrouter import OpenRouterModel
        from pydantic_ai.providers.openrouter import OpenRouterProvider

        # Only hosts OpenRouter lists as not collecting what's sent. A free model's host can
        # change; if none qualifies the request fails and the chain moves on.
        return OpenRouterModel(model_name.split(":", 1)[1], provider=OpenRouterProvider(api_key=api_key),
                               settings={"openrouter_provider": {"data_collection": "deny"}})
    return infer_model(model_name, provider_factory=lambda provider: infer_provider_class(provider)(api_key=api_key))


def get_provider_display(model_entry: dict, provider_map: dict | None = None) -> str:
    """Get display name for a model entry.

    Uses the 'display' field if present, otherwise auto-generates from
    provider displayname + model name.
    """
    if model_entry.get("display"):
        return model_entry["display"]

    pmap = provider_map or _provider_map()
    pconf = pmap.get(model_entry["provider"], {})
    displayname = pconf.get("displayname", model_entry["provider"])
    return f"{displayname} {model_entry['model']}"


def get_model_from_config(user_id: str | None = None):
    """The first viable model in the config, ready to run: an OpenAIChatModel for
    base_url providers (HCAI/BYOK), otherwise the provider's own model class."""
    for model_entry in _get_models():
        if not _is_chat_model(model_entry) or model_entry.get("tag_only") or not _may_use(model_entry, user_id):
            continue
        pid = model_entry["provider"]
        pconf = _provider_map().get(pid, {})
        api_key = provider_api_key(pconf)

        if not api_key:
            continue

        model_name = model_entry["model"]

        if pconf.get("api_url"):
            from pydantic_ai.models.openai import OpenAIChatModel
            from pydantic_ai.providers.openai import OpenAIProvider

            return OpenAIChatModel(
                model_name,
                provider=OpenAIProvider(
                    base_url=pconf["api_url"],
                    api_key=api_key,
                ),
            )

        return build_model(model_name, api_key)

    raise no_provider_error()


def no_provider_error() -> RuntimeError:
    """The error for no usable provider, naming every key providers.json reads."""
    names = [n for p in _get_providers() for n in (p.get("api_key_env_var_name"), *(p.get("fallback_api_key_env_var_names") or [])) if n]
    return RuntimeError("No AI provider configured. Set at least one supported provider key: "
                        + ", ".join(dict.fromkeys(names)) + ".")


# Image-gen quality -> the providers.json tag that model is declared under.
# "high" (google/gemini-3-pro-image-preview) and "low"
# (google/gemini-2.5-flash-image) — see agent.tools.image_gen.
_IMAGE_QUALITY_TAGS = {"high": "image-high", "low": "image-low"}


def build_image_provider_order(quality: str) -> list[dict]:
    """Ordered list of reachable kind=="image" model configs (see
    _is_chat_model) for `quality` ("high"/"low", case-insensitive; anything
    else falls back to "low"): the model tagged for the requested quality
    comes first, then the model tagged for the OTHER quality — so
    agent.tools.image_gen can fall back to it if the first one's provider is
    down, without the caller having to know which model that is. Quality only
    orders these HCAI-routed candidates; it has no bearing on whether a BYOK
    endpoint is used at all (the caller checks that separately, first).

    Each dict has {model, base_url, api_key, display, provider} — the same
    shape build_provider_order's config dicts use (plus the raw provider id,
    so a caller can recognize a family-wide outage the way
    agent.agent._run_with_provider_chain does), so callers can pass them
    straight to the same OpenAI-compatible request helper. A model whose
    provider has no env var set is skipped, same as build_provider_order.
    """
    primary_tag = _IMAGE_QUALITY_TAGS.get((quality or "").strip().lower(), _IMAGE_QUALITY_TAGS["low"])
    other_tag = next(t for t in _IMAGE_QUALITY_TAGS.values() if t != primary_tag)

    pmap = _provider_map()
    ordered: list[dict] = []
    for wanted_tag in (primary_tag, other_tag):
        for model_entry in _get_models():
            if model_entry.get("kind") != "image":
                continue
            if wanted_tag not in (model_entry.get("tags") or []):
                continue
            pid = model_entry["provider"]
            pconf = pmap.get(pid)
            if not pconf:
                continue
            api_key = provider_api_key(pconf)
            if not api_key:
                continue
            ordered.append({
                "model": model_entry["model"],
                "base_url": pconf.get("api_url"),
                "api_key": api_key,
                "display": get_provider_display(model_entry, pmap),
                "provider": pid,
            })
    return ordered


def build_jev_provider_order() -> list[dict]:
    """Reachable kind=="jev" entries: TypeSafe's Jev "System One" model, which
    answers typed questions (yes/no, choice, score) instead of writing text —
    see agent.tool_preload. Never part of the chat chain (see _is_chat_model).

    Each dict has {name, model, url, api_key, display, provider}. `name`
    ("hcai_jev", or "hcai_jev_1" for a second one) is its agent.fallback_cache
    key; `url` is the provider's api_url plus the entry's `api_path`.
    """
    pmap = _provider_map()
    ordered: list[dict] = []
    per_provider: dict[str, int] = {}
    for model_entry in _get_models():
        if model_entry.get("kind") != "jev":
            continue
        pid = model_entry["provider"]
        pconf = pmap.get(pid)
        if not pconf or not pconf.get("api_url"):
            continue
        api_key = provider_api_key(pconf)
        if not api_key:
            continue
        index = per_provider.get(pid, 0)
        per_provider[pid] = index + 1
        ordered.append({
            "name": f"{pid}_jev" if index == 0 else f"{pid}_jev_{index}",
            "model": model_entry["model"],
            "url": pconf["api_url"].rstrip("/") + model_entry.get("api_path", "/jev/systemone"),
            "api_key": api_key,
            "display": get_provider_display(model_entry, pmap),
            "provider": pid,
        })
    return ordered
