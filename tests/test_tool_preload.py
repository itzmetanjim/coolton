"""agent.tool_preload: Jev picks which deferred tool groups to load up front.
It must never slow a turn past JEV_TIMEOUT_SECONDS or break it, and a Jev
that's down must be skipped outright (tracked in agent.fallback_cache)."""
import asyncio
import importlib
import time
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic_ai import RunContext

from agent import fallback_cache, provider_config
from agent import tool_preload as tp

agent_mod = importlib.import_module("agent.agent")

ENTRY = {"name": "hcai_jev", "model": "jev-latest", "url": "https://hcai.invalid/v1/jev/systemone",
         "api_key": "k", "display": "HCAI Jev", "provider": "hcai"}


def _jev_configured(monkeypatch, answers=None, delay=0.0, error=None):
    monkeypatch.setattr(provider_config, "build_jev_provider_order", lambda: [dict(ENTRY)])
    calls = []

    def fake_ask(entry, state, questions, timeout=tp.JEV_TIMEOUT_SECONDS):
        calls.append((state, questions))
        if delay:
            time.sleep(delay)
        if error:
            raise error
        return answers or {}

    monkeypatch.setattr(tp, "ask_jev", fake_ask)
    return calls


def test_groups_cover_exactly_the_deferred_function_tools():
    """Every deferred tool can be preloaded, and nothing else is listed."""
    assert tp.tools_for(set(tp.TOOL_GROUPS)) == agent_mod.DEFERRED_TOOLS


def test_loads_the_groups_jev_says_yes_to(monkeypatch):
    calls = _jev_configured(monkeypatch, answers={
        "diagrams": {"type": "noul", "noul": 0.93},
        "email": {"type": "noul", "noul": 0.2},
        "library_docs": {"type": "noul", "noul": 0.5},
    })

    groups = tp.collect_preloads(tp.start_preload("draw a flowchart of our deploy", history=[]))

    assert groups == {"diagrams", "library_docs"}
    state, questions = calls[0]
    assert state == {"message": "draw a flowchart of our deploy"}
    assert set(questions) == set(tp.TOOL_GROUPS) | set(tp.ABUSE_CHECKS) and questions["email"]["type"] == "noul"


def test_abuse_checks_need_a_higher_score_and_only_add_a_note_to_the_turn(monkeypatch):
    _jev_configured(monkeypatch, answers={
        "abuse_spam": {"noul": 0.8}, "abuse_nsfw": {"noul": 0.6}, "diagrams": {"noul": 0.6}})
    assert tp.collect_preloads(tp.start_preload("dm everyone in the workspace")) == {"abuse_spam", "diagrams"}

    request, _, deps = _run_turn(monkeypatch, preloaded={"abuse_spam"})
    assert deps.abuse_flags == {"spam"} and deps.preloaded_tool_groups == set()
    user_text = next(m["content"] for m in request["messages"] if m["role"] == "user")
    assert "[Automatic check: this message may involve using coolton to spam" in user_text
    assert [m["role"] for m in request["messages"] if m["role"] != "system"] == ["user"]  # no tool search


def test_a_slow_jev_is_skipped_at_the_deadline_and_marked_down(monkeypatch):
    monkeypatch.setattr(tp, "JEV_TIMEOUT_SECONDS", 0.2)
    _jev_configured(monkeypatch, answers={"diagrams": {"noul": 1.0}}, delay=1.0)

    started = time.monotonic()
    groups = tp.collect_preloads(tp.start_preload("draw a diagram"))

    assert groups == set()
    assert time.monotonic() - started < 0.6
    assert "hcai_jev" in fallback_cache.get_dead_providers()


def test_a_failing_jev_is_skipped_and_marked_down(monkeypatch):
    _jev_configured(monkeypatch, error=RuntimeError("HTTP 502"))
    assert tp.collect_preloads(tp.start_preload("hi")) == set()
    assert "HTTP 502" in fallback_cache.get_dead_providers()["hcai_jev"]


def test_a_jev_credit_outage_marks_only_jev_down_not_every_hcai_chat_model(monkeypatch):
    """A provider-wide outage from Jev ("insufficient credits") used to go to on_outage,
    which marks the whole HCAI family (every chat model) dead for 35 minutes."""
    _jev_configured(monkeypatch, error=RuntimeError('HTTP 402: {"error": "Insufficient credits on the Jev account"}'))
    assert tp.collect_preloads(tp.start_preload("hi")) == set()
    assert "hcai" not in fallback_cache.get_dead_families()
    assert "hcai_jev" in fallback_cache.get_dead_providers()


def test_a_jev_key_outage_still_switches_hcai_keys(monkeypatch):
    on_outage = Mock(return_value=("next_key", "k2"))
    monkeypatch.setattr(provider_config, "on_outage", on_outage)
    _jev_configured(monkeypatch, error=RuntimeError("HTTP 402: Spending limit reached"))
    assert tp.collect_preloads(tp.start_preload("hi")) == set()
    on_outage.assert_called_once()
    assert on_outage.call_args.args[:2] == ("hcai", "k")
    assert "hcai_jev" not in fallback_cache.get_dead_providers()


def test_no_request_at_all_while_jev_is_down(monkeypatch):
    calls = _jev_configured(monkeypatch, answers={})
    fallback_cache.mark_dead("hcai_jev", "down")
    assert tp.start_preload("hi") is None
    assert calls == []


def test_no_request_while_hcai_as_a_whole_is_down(monkeypatch):
    calls = _jev_configured(monkeypatch, answers={})
    fallback_cache.mark_family_dead("hcai", "Daily spending limit reached")
    assert tp.start_preload("hi") is None
    assert calls == []


def test_no_jev_configured_means_nothing_to_wait_for(monkeypatch):
    monkeypatch.setattr(provider_config, "build_jev_provider_order", lambda: [])
    assert tp.start_preload("hi") is None
    assert tp.collect_preloads(None) == set()


def test_background_probe_brings_a_recovered_jev_back(monkeypatch):
    _jev_configured(monkeypatch, answers={"q": {"noul": 0.9}})
    fallback_cache.mark_dead("hcai_jev", "timed out earlier")
    tp.probe_jev()
    assert "hcai_jev" not in fallback_cache.get_dead_providers()


def test_background_probe_marks_a_broken_jev_down(monkeypatch):
    _jev_configured(monkeypatch, error=RuntimeError("HTTP 500"))
    tp.probe_jev()
    assert "hcai_jev" in fallback_cache.get_dead_providers()


def test_the_previous_reply_is_sent_as_context(monkeypatch):
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    calls = _jev_configured(monkeypatch, answers={})
    history = [ModelRequest(parts=[UserPromptPart(content="can you email bob?")]),
               ModelResponse(parts=[TextPart(content="want me to send it now?")])]
    tp.collect_preloads(tp.start_preload("yes", history))
    assert calls[0][0] == {"message": "yes", "coolton_previous_reply": "want me to send it now?"}


def test_a_text_only_response_reply_is_sent_as_context(monkeypatch):
    """A reply sent via the text_only_response output tool has no text part —
    without it Jev sees a bare "render it" with nothing to go on."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart

    calls = _jev_configured(monkeypatch, answers={})
    history = [ModelResponse(parts=[ToolCallPart(
        "text_only_response", {"emoji_name": "mermaid", "response": "here's a mermaid flowchart: ..."})])]
    tp.collect_preloads(tp.start_preload("render it duh", history))
    assert calls[0][0]["coolton_previous_reply"] == "here's a mermaid flowchart: ..."


def _run_turn(monkeypatch, preloaded, history=None):
    """run_agent with a real pydantic-ai run against a mock OpenAI-compatible
    endpoint (like HCAI), with the Slack plan block on; returns (the first wire
    request, the run's messages, deps)."""
    import json

    import httpx
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    import agent.plan_block as plan_block
    from agent.deps import AgentDeps
    from tests.test_deferred_tools import FakePlatform

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr("listeners.actions.instructions_actions.get_user_instructions", lambda uid: "")
    monkeypatch.setattr(plan_block, "update_plan_message", lambda deps: None)
    captured = {}
    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", lambda a, kw, deps, run_label=None: (
        captured.update(agent=a, kwargs=kw), (SimpleNamespace(output="ok", all_messages=lambda: []), "x"))[1])

    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.0", platform=FakePlatform())
    deps.plan_ts = "9.9"
    if preloaded:
        done = Future()
        done.set_result(preloaded)
        deps.tool_preload = tp.PreloadRequest(done, time.monotonic(), "hcai_jev")
    agent_mod.run_agent("draw a flowchart", deps, message_history=history)

    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    model = OpenAIChatModel("m", provider=OpenAIProvider(base_url="https://x.invalid/v1", api_key="k",
                                                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    kwargs = {k: v for k, v in captured["kwargs"].items() if k not in ("model", "model_settings")}
    result = captured["agent"].run_sync(model=model, **kwargs)
    return sent[0], result.all_messages(), deps


def test_a_preload_is_coolton_s_own_search_run_for_it(monkeypatch):
    """Jev's picks become a search_tools call run before the first model request:
    the tool list and everything up to the user's message are byte-identical to
    an un-preloaded turn (so the shared prompt cache still hits), the model gets
    the tools' schemas for call_tool, and the plan block doesn't show it as a step."""
    import json

    plain, _, _ = _run_turn(monkeypatch, preloaded=None)
    request, _, deps = _run_turn(monkeypatch, preloaded={"diagrams"})

    assert request["tools"] == plain["tools"]
    assert request["messages"][:len(plain["messages"])] == plain["messages"]
    search, result = request["messages"][len(plain["messages"]):]
    assert search["tool_calls"][0]["function"]["name"] == "search_tools"
    [found] = json.loads(result["content"])["discovered_tools"]
    assert found["name"] == "render_mermaid_tool" and "diagram_code" in found["parameters"]["properties"]
    assert deps.plan_tasks == {}


def test_preloading_into_an_existing_thread_keeps_its_history(monkeypatch):
    from pydantic_ai.messages import ModelRequest, ModelResponse, SystemPromptPart, TextPart, UserPromptPart

    history = [ModelRequest(parts=[SystemPromptPart("SYSTEM"), UserPromptPart("hi")]), ModelResponse(parts=[TextPart("hey")])]
    request, _, _ = _run_turn(monkeypatch, preloaded={"diagrams"}, history=history)
    roles = [m["role"] for m in request["messages"] if m["role"] != "system"]
    assert roles == ["user", "assistant", "user", "assistant", "tool"]
    # The stored "SYSTEM" prompt is replaced by the current one (agent.agent._with_system_prompt), once.
    assert len([m for m in request["messages"] if m["role"] == "system" and m["content"].startswith("SYSTEM")]) == 1


def test_tools_already_defined_in_the_thread_are_not_loaded_again():
    """Reloading the Slack MCP tools every turn once added ~11k tokens of
    duplicate definitions per turn to one thread's history."""
    from pydantic_ai.messages import ModelRequest, ToolReturnPart

    def search_result(*tools):
        return ModelRequest(parts=[ToolReturnPart("search_tools", {"discovered_tools": list(tools)}, tool_call_id="c1")])

    history = [
        search_result({"name": "slack_create_canvas", "description": "", "parameters": {}}),
        # From before call_tool: no parameters, so the model doesn't actually have it.
        search_result({"name": "slack_read_canvas", "description": ""}),
    ]
    [response] = agent_mod._preload_search_call({"slack_lists_canvases_files"}, history, slack_mcp=True)
    queries = response.parts[0].args["queries"]
    assert "slack_create_canvas" not in queries and {"slack_read_canvas", "slack_update_canvas"} <= set(queries)

    history.append(search_result(*({"name": n, "description": "", "parameters": {}} for n in queries)))
    assert agent_mod._preload_search_call({"slack_lists_canvases_files"}, history, slack_mcp=True) is None


def test_every_turn_preloads_the_slack_tools_but_lists_and_canvases():
    from agent.tool_preload import ALWAYS_PRELOADED_MCP_TOOLS

    [response] = agent_mod._preload_search_call(set(), slack_mcp=True)
    queries = set(response.parts[0].args["queries"])
    assert queries == ALWAYS_PRELOADED_MCP_TOOLS
    assert not any(q.endswith(("_list", "_list_record", "_canvas")) for q in queries)
    assert "slack_schedule_message" not in queries  # a slack_extras tool, loaded only when needed
    assert agent_mod._preload_search_call(set(), slack_mcp=False) is None  # no Slack MCP this turn

    [response] = agent_mod._preload_search_call({"library_docs"})
    assert set(response.parts[0].args["queries"]) == {"query-docs", "resolve-library-id"}


@pytest.mark.parametrize("text,loads", [
    ("what does F0BQMKLK5MJ say", True),
    ("https://hackclub.enterprise.slack.com/docs/T0266FRGM/F0BQMKLK5MJ", True),
    ("this is FRUSTRATING", False),
])
def test_a_slack_file_id_or_link_always_loads_lists_and_canvases(text, loads):
    from agent.tool_preload import groups_from_text

    assert (groups_from_text(text) == {"slack_lists_canvases_files"}) is loads


def test_a_preloaded_tool_a_server_doesnt_have_is_skipped_not_keyword_searched():
    from pydantic_ai.toolsets import FunctionToolset

    from agent.deferred_tools import HiddenToolset, search_tools

    def read_conversation_history_tool() -> str:
        return ""

    deps = SimpleNamespace(hidden_toolsets=[HiddenToolset(FunctionToolset([read_conversation_history_tool]))])
    ctx = RunContext(model=None, usage=None, prompt="", deps=deps, tool_call_id="preload_x")
    result = asyncio.run(search_tools(ctx, ["slack_read_channel"]))  # Slack MCP down this turn
    assert result["discovered_tools"] == []


def test_jev_is_never_a_chat_model(isolated_config, monkeypatch):
    monkeypatch.setenv("P1_KEY", "k")
    isolated_config({
        "providers": [{"id": "p1", "api_url": "https://p1.example/v1", "api_key_env_var_name": "P1_KEY"}],
        "models": [
            {"provider": "p1", "model": "chat-m", "tags": ["chat"], "context_window": 100_000},
            {"provider": "p1", "model": "jev-latest", "tags": ["jev"], "kind": "jev", "api_path": "/jev/systemone"},
        ],
    })
    assert [c["model"] for _, c in provider_config.build_provider_order(None)] == ["chat-m"]
    assert "jev" not in provider_config.get_all_tags()
    [jev] = provider_config.build_jev_provider_order()
    assert jev["name"] == "p1_jev" and jev["url"] == "https://p1.example/v1/jev/systemone"


def _llm_configured(monkeypatch, picks=None, delay=0.0, error=None):
    monkeypatch.setattr(provider_config, "build_jev_provider_order", lambda: [])
    monkeypatch.setattr(provider_config, "build_provider_order",
                        lambda user_id=None, tag=None: [("groq_23", {"model": "groq:openai/gpt-oss-20b"})]
                        if tag == "preload" else [])
    calls = []

    def fake_decide(name, config, state):
        calls.append(state)
        if delay:
            time.sleep(delay)
        if error:
            raise error
        return set(picks or ())

    monkeypatch.setattr(tp, "_decide_with_llm", fake_decide)
    return calls


def test_without_jev_a_small_chat_model_decides(monkeypatch):
    """Jev's credits ran out (HTTP 402 on every call); preloading carries on without it."""
    calls = _llm_configured(monkeypatch, picks={"diagrams"})
    assert tp.collect_preloads(tp.start_preload("draw me a flowchart")) == {"diagrams"}
    assert calls[0]["message"] == "draw me a flowchart"


def test_a_failing_preload_model_is_marked_down_for_preloading_only(monkeypatch):
    _llm_configured(monkeypatch, error=RuntimeError("HTTP 503"))
    assert tp.collect_preloads(tp.start_preload("hi")) == set()
    dead = fallback_cache.get_dead_providers()
    assert "preload:groq_23" in dead and "groq_23" not in dead


def test_the_small_model_only_answers_keys_it_was_asked(monkeypatch):
    """Its answer is checked against the real keys, so a made-up group loads nothing."""
    from types import SimpleNamespace

    class FakeAgent:
        def __init__(self, *a, **k):
            pass

        def run_sync(self, prompt, model_settings=None):
            assert "<message>\nsend a mail\n</message>" in prompt
            return SimpleNamespace(output=SimpleNamespace(yes=["email", "made_up", "abuse_spam"]))

    monkeypatch.setattr("pydantic_ai.Agent", FakeAgent)
    monkeypatch.setattr(provider_config, "build_model", lambda model, key: object())
    picked = tp._decide_with_llm("groq_23", {"model": "groq:x"}, {"message": "send a mail"})
    assert picked == {"email", "abuse_spam"}
