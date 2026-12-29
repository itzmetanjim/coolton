"""The weekly maintenance run's own tools (agent.maintenance): feedback, conversation logs,
the provider probe history, and what each provider serves.

They're in the tool list only when `AgentDeps.maintenance` is set (agent.agent and
agent.subagents leave them out otherwise, and code_mode never offers them), and each
refuses on its own too, so no other turn can reach coolton's logs or feedback. Secrets are
redacted from everything they return. Conversations from channels tagged no-agent-reads
(RFC 2i) are left out, and so are the rated replies feedback quotes from them.

Registered on the agent in agent.agent; nothing here imports agent.agent at import time.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone

from pydantic_ai import RunContext

from agent.deps import AgentDeps
from agent.redact import redact

logger = logging.getLogger(__name__)

TOOL_NAMES = frozenset({
    "maintenance_read_feedback", "maintenance_list_conversations", "maintenance_read_conversation",
    "maintenance_provider_probes", "maintenance_provider_models", "maintenance_try_model",
})
REFUSAL = "Error: this tool is only for coolton's weekly maintenance run."
CONVERSATION_ROOTS = ("conversation_logs", "web_conversations")
PAGE_CHARS = 30_000
LIST_LIMIT = 60
SCAN_CACHE_SECONDS = 10 * 60
# Where providers without an api_url in providers.json list their models.
MODEL_LIST_URLS = {
    "groq": "https://api.groq.com/openai/v1",
    "openrouter_fb": "https://openrouter.ai/api/v1",
}

_scan_lock = threading.Lock()
_scan_cache: dict = {"at": 0.0, "summaries": []}


def _allowed(ctx: RunContext[AgentDeps]) -> bool:
    return bool(getattr(ctx.deps, "maintenance", False))


def _when(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "?"


def maintenance_read_feedback(ctx: RunContext[AgentDeps], since_days: int = 0) -> str:
    """Every piece of feedback people gave coolton: 👍/👎 ratings (with the rated reply and any
    comment) and reports filed with submit_feedback_tool. Oldest first.

    Args:
        since_days: only feedback from the last this-many days; 0 for all of it.
    """
    if not _allowed(ctx):
        return REFUSAL
    from agent.feedback_store import _load

    cutoff = time.time() - since_days * 86400 if since_days > 0 else 0
    records = sorted(_load().values(), key=lambda r: r.get("created_at") or 0)
    lines = []
    for r in records:
        if (r.get("updated_at") or r.get("created_at") or 0) < cutoff:
            continue
        what = r.get("rating") or r.get("kind") or "?"
        where = r.get("channel_id", "?") + (f" thread {r['thread_ts']}" if r.get("thread_ts") else "")
        lines.append(f"- {_when(r.get('created_at'))} · {what} · from {r.get('user_id', '?')} in {where}")
        if r.get("comment"):
            lines.append(f"  comment: {r['comment']}")
        if r.get("response_text"):
            # The rated reply is that thread's content: left out for no-agent-reads channels,
            # like their conversations (the rating and the comment, written to coolton, stay).
            if _channel_readable(r.get("channel_id") or ""):
                lines.append(f"  rated reply: {r['response_text']}")
            else:
                lines.append("  rated reply: (left out: its channel is tagged no-agent-reads)")
    return redact("\n".join(lines)) if lines else "No feedback in that period."


def _summaries() -> list[dict]:
    """Every saved conversation's summary, newest first (cached for a few minutes: a scan
    reads every log)."""
    import coolton_convs

    with _scan_lock:
        if time.time() - _scan_cache["at"] < SCAN_CACHE_SECONDS:
            return _scan_cache["summaries"]
        summaries = []
        for root in CONVERSATION_ROOTS:
            if os.path.exists(root):
                summaries += coolton_convs.scan(root)["summaries"]
        for summary in summaries:  # a short id: the file relative to the app, and its part
            summary["key"] = os.path.relpath(summary["path"]) + (f"#{summary['subkey']}" if summary.get("subkey") else "")
        summaries.sort(key=lambda s: s.get("updated") or 0, reverse=True)
        _scan_cache.update(at=time.time(), summaries=summaries)
        return summaries


def _channel_readable(channel_id: str) -> bool:
    from agent.rfc_tags import read_error

    return channel_id.startswith("web:") or read_error(channel_id) is None


def _readable(summary: dict) -> bool:
    return _channel_readable(summary.get("channel_id") or "")


def maintenance_list_conversations(ctx: RunContext[AgentDeps], days: int = 8, query: str = "",
                                   offset: int = 0) -> str:
    """List coolton's saved conversations (Slack threads and web chats), newest first: id,
    when, where, who, how many messages and tool calls, the model, and the opening message.
    Read one with maintenance_read_conversation(id).

    Args:
        days: only conversations updated in the last this-many days (0 for all).
        query: only conversations containing this text anywhere (messages, tool calls, results).
        offset: skip this many results (the list shows LIST_LIMIT at a time).
    """
    if not _allowed(ctx):
        return REFUSAL
    import coolton_convs

    summaries = _summaries()
    if days > 0:
        cutoff = time.time() - days * 86400
        summaries = [s for s in summaries if (s.get("updated") or 0) >= cutoff]
    if query.strip():
        hits: dict = {}
        for root in CONVERSATION_ROOTS:
            if os.path.exists(root):
                hits.update(coolton_convs.search(root, query.strip()))
        hit_keys = {os.path.relpath(key.split("#")[0]) + ("#" + key.split("#", 1)[1] if "#" in key else "") for key in hits}
        summaries = [s for s in summaries if s["key"] in hit_keys]
    summaries = [s for s in summaries if _readable(s)]
    page = summaries[offset:offset + LIST_LIMIT]
    if not page:
        return "No conversations match."
    lines = [f"{len(summaries)} conversation(s); showing {offset + 1}–{offset + len(page)}."]
    for s in page:
        people = ", ".join(s.get("people") or []) or "?"
        lines.append(
            f"- id `{s['key']}` · {_when(s.get('updated'))} · {s.get('where')} · {people} · "
            f"{s.get('turns', 0)} msg, {s.get('tools', 0)} tool calls · {s.get('model') or '?'}\n"
            f"  {coolton_convs.one_line(s.get('title') or '', 140)}")
    if offset + len(page) < len(summaries):
        lines.append(f"(more: offset={offset + len(page)})")
    return redact("\n".join(lines))


def maintenance_read_conversation(ctx: RunContext[AgentDeps], conversation_id: str, offset: int = 0) -> str:
    """Read one saved conversation in full as Markdown (every message, coolton's replies, each
    tool call with its arguments and result), PAGE_CHARS characters at a time.

    Args:
        conversation_id: the id from maintenance_list_conversations.
        offset: the character to start at, for the next page.
    """
    if not _allowed(ctx):
        return REFUSAL
    import coolton_convs

    summary = next((s for s in _summaries() if s["key"] == conversation_id), None)
    if summary is None:
        return "Error: no conversation with that id (ids come from maintenance_list_conversations)."
    if not _readable(summary):
        return "Error: that conversation's channel is tagged no-agent-reads (RFC 2i), so it isn't read."
    try:
        conv = coolton_convs.load_conversation(summary["path"], summary.get("subkey"))
    except Exception as e:
        return f"Error: couldn't read it: {e}"
    text = redact(coolton_convs.export_markdown(conv))
    page = text[offset:offset + PAGE_CHARS]
    more = offset + len(page) < len(text)
    tail = f"\n\n(characters {offset}–{offset + len(page)} of {len(text)}; next: offset={offset + len(page)})" if more else ""
    return page + tail


def maintenance_provider_probes(ctx: RunContext[AgentDeps]) -> str:
    """The last three background provider probes in full (every model in the chain: ok or
    not, how long it took, and the reply or the error), newest last. Secrets redacted."""
    if not _allowed(ctx):
        return REFUSAL
    from agent.provider_probe import recent_probe_runs

    runs = recent_probe_runs()
    if not runs:
        return "No probe has been recorded yet (they run every few minutes after a restart)."
    out = []
    for run in runs:
        out.append(f"## Probe at {_when(run.get('at'))} UTC")
        for r in run.get("results") or []:
            mark = "ok" if r.get("ok") else "FAILED"
            out.append(f"- {r.get('name')} ({r.get('display')}): {mark} in {r.get('seconds')}s: {r.get('detail', '')}")
    return redact("\n".join(out))


def _provider(provider_id: str) -> dict | None:
    from agent import provider_config

    return next((p for p in provider_config._load().get("providers", []) if p.get("id") == provider_id), None)


def _per_million(value) -> str:
    try:
        return f"${float(value) * 1e6:.4g}"
    except (TypeError, ValueError):
        return "?"


def maintenance_provider_models(ctx: RunContext[AgentDeps], provider_id: str, query: str = "") -> str:
    """What one provider in providers.json serves right now, from its /models list: model id,
    release date when given, context window, and prices per million tokens (prompt, cached
    prompt, output) when given. Up to 200 lines.

    Args:
        provider_id: a provider's "id" in providers.json (e.g. "hcai", "groq").
        query: only models whose id contains this text (e.g. "deepseek").
    """
    if not _allowed(ctx):
        return REFUSAL
    import httpx

    from agent import provider_config

    pconf = _provider(provider_id)
    if pconf is None:
        return f"Error: no provider {provider_id!r} in providers.json."
    base = (pconf.get("api_url") or MODEL_LIST_URLS.get(provider_id) or "").rstrip("/")
    if not base:
        return f"Error: don't know where {provider_id} lists its models."
    key = provider_config.provider_api_key(pconf)
    try:
        response = httpx.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=30)
        response.raise_for_status()
        models = response.json().get("data") or []
    except Exception as e:
        return redact(f"Error: couldn't list {provider_id}'s models: {e}")
    needle = query.strip().lower()
    lines = []
    for m in sorted(models, key=lambda m: m.get("id", "")):
        model_id = m.get("id", "")
        if needle and needle not in model_id.lower():
            continue
        parts = [model_id]
        if m.get("created"):
            parts.append(f"released {_when(m['created'])[:10]}")
        if m.get("context_length") or m.get("context_window"):
            parts.append(f"context {m.get('context_length') or m.get('context_window')}")
        pricing = m.get("pricing") or {}
        if pricing:
            parts.append(f"prompt {_per_million(pricing.get('prompt'))}, cached {_per_million(pricing.get('input_cache_read'))}, "
                         f"output {_per_million(pricing.get('completion'))}")
        modalities = (m.get("architecture") or {}).get("input_modalities")
        if modalities:
            parts.append("in: " + "/".join(modalities))
        lines.append("- " + " · ".join(parts))
    if not lines:
        return f"{provider_id} lists no models matching {query!r}."
    more = f"\n({len(lines) - 200} more: narrow the query)" if len(lines) > 200 else ""
    return redact(f"{len(lines)} model(s) at {provider_id}:\n" + "\n".join(lines[:200]) + more)


async def maintenance_try_model(ctx: RunContext[AgentDeps], provider_id: str, model: str) -> str:
    """Run one real request against a model, the way a coolton turn would (a long system
    prompt and two tools it must call), to check it works before putting it in the chain.

    Args:
        provider_id: a provider's "id" in providers.json.
        model: the model name as it would be written in providers.json (e.g.
            "deepseek/deepseek-v4.1-flash-1214", or "groq:openai/gpt-oss-120b").
    """
    if not _allowed(ctx):
        return REFUSAL
    from pydantic_ai import Agent

    from agent import provider_config
    from agent.agent import chain_model, with_ignored_upstreams

    pconf = _provider(provider_id)
    if pconf is None:
        return f"Error: no provider {provider_id!r} in providers.json."
    config = {"model": model, "base_url": pconf.get("api_url"), "api_key": provider_config.provider_api_key(pconf) or "",
              "openrouter_routing": bool(pconf.get("openrouter_routing"))}
    calls = []

    def add(a: int, b: int) -> int:
        """Add two numbers."""
        calls.append("add")
        return a + b

    def shout(text: str) -> str:
        """Uppercase a piece of text."""
        calls.append("shout")
        return text.upper()

    filler = ("You are a helpful assistant in a team chat. Follow the user's instructions exactly. " * 40 + "\n") * 25
    started = time.time()
    try:
        probe = Agent(chain_model(config), tools=[add, shout], instructions=filler)
        # awaited, not run_sync: this tool is called from inside the maintenance run, and
        # pydantic_ai rejects a nested sync run (it would deadlock the run's event loop)
        result = await probe.run("Use the add tool for 17+25, then the shout tool on 'done', then reply with both results.",
                                 model_settings=with_ignored_upstreams(config, {"timeout": 120}))
    except Exception as e:
        return redact(f"FAILED after {time.time() - started:.1f}s: {type(e).__name__}: {str(e)[:600]}")
    usage = result.usage() if callable(result.usage) else result.usage
    verdict = "OK" if {"add", "shout"} <= set(calls) else "ANSWERED, but didn't call both tools"
    return (f"{verdict} in {time.time() - started:.1f}s · tools called: {calls or 'none'} · "
            f"input tokens {getattr(usage, 'input_tokens', '?')} · reply: {str(result.output)[:300]!r}")


TOOLS = (
    maintenance_read_feedback, maintenance_list_conversations, maintenance_read_conversation,
    maintenance_provider_probes, maintenance_provider_models, maintenance_try_model,
)
assert {t.__name__ for t in TOOLS} == TOOL_NAMES
