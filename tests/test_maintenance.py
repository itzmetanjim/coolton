"""agent.maintenance and its tools (agent.tool_groups.maintenance): the weekly maintenance
run starts when due and only while HCAI is up, and only it reads feedback and logs."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent import maintenance
from agent.tool_groups import maintenance as tools


def _ts(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _ctx(maintenance_run=True):
    return SimpleNamespace(deps=SimpleNamespace(maintenance=maintenance_run))


# --- when it runs --------------------------------------------------------------------------

def test_it_is_due_from_monday_15_utc_until_it_runs():
    monday_slot = _ts(2026, 12, 28, 15)  # a Monday
    assert maintenance.last_slot(monday_slot - 1) == _ts(2026, 12, 21, 15)
    assert maintenance.last_slot(monday_slot) == monday_slot
    assert maintenance.last_slot(_ts(2027, 1, 2, 9)) == monday_slot  # the Saturday after

    maintenance._save({"last_run_at": _ts(2026, 12, 21, 16)})
    assert not maintenance.is_due(monday_slot - 60)
    assert maintenance.is_due(monday_slot + 60)
    maintenance._save({"last_run_at": monday_slot + 120})
    assert not maintenance.is_due(_ts(2027, 1, 3, 23))


def test_a_new_server_waits_for_the_next_slot_instead_of_running_at_once(monkeypatch):
    started = []
    monkeypatch.setattr(maintenance, "start", lambda reason="scheduled": started.append(reason))
    monkeypatch.setattr(maintenance, "hcai_up", lambda: (True, ""))
    maintenance.tick()
    assert started == [] and not maintenance.is_due()


@pytest.fixture
def due(monkeypatch):
    maintenance._save({"last_run_at": 1.0})
    started = []
    monkeypatch.setattr(maintenance, "is_due", lambda now=None: True)
    monkeypatch.setattr(maintenance, "start", lambda reason="scheduled": started.append(reason) or "started")
    return started


def test_a_due_run_waits_while_hcai_is_down_and_starts_once_it_is_up(due, monkeypatch):
    monkeypatch.setattr(maintenance, "hcai_up", lambda: (False, "HCAI reports 'down'"))
    maintenance.tick()
    maintenance.tick()
    assert due == [] and maintenance._load()["waiting_since"]

    monkeypatch.setattr(maintenance, "hcai_up", lambda: (True, ""))
    maintenance.tick()
    assert due == ["scheduled"]


def test_a_run_already_going_isnt_started_again(due, monkeypatch):
    monkeypatch.setattr(maintenance, "hcai_up", lambda: (True, ""))
    maintenance._running.set()
    try:
        maintenance.tick()
    finally:
        maintenance._running.clear()
    assert due == []


@pytest.mark.parametrize("status,dead,up", [
    ({"status": "up", "balanceRemaining": 29.1}, {}, True),
    ({"status": "down", "balanceRemaining": -0.2}, {}, False),
    ({"status": "up", "balanceRemaining": 0.01}, {}, False),
    ({"status": "up", "balanceRemaining": 29.1}, {"hcai": "every key out of credits"}, False),
    (None, {}, False),
])
def test_hcai_counts_as_up_only_when_its_status_and_cooltons_own_marks_agree(monkeypatch, status, dead, up):
    monkeypatch.setattr("agent.hcai_status.fetch_status", lambda: status)
    monkeypatch.setattr("agent.fallback_cache.get_dead_families", lambda: dead)
    ok, why = maintenance.hcai_up()
    assert ok is up and (ok or why)


def test_only_the_maintainer_in_a_maintenance_thread_continues_it(monkeypatch):
    monkeypatch.setattr("agent.admin_alerts.MAINTAINER_ID", "U0MAINT001")
    maintenance._save({"threads": [["D0MAINT001", "5.5"]]})
    assert maintenance.maintenance_turn("D0MAINT001", "5.5", "U0MAINT001")
    assert not maintenance.maintenance_turn("D0MAINT001", "5.5", "U0OTHER001")
    assert not maintenance.maintenance_turn("D0MAINT001", "6.6", "U0MAINT001")
    assert not maintenance.maintenance_turn("D0MAINT001", "5.5", "AUTOMATED", on_behalf_of="U0MAINT001")


def test_the_prompt_says_when_the_last_run_was():
    text = maintenance.prompt(_ts(2026, 12, 21, 15))
    assert "2026-12-21 15:00 UTC" in text and "{" not in text


def test_the_prompt_has_no_live_directive_in_it():
    """run_agent_turn parses directives out of the prompt like any message: a live
    `[!WITH:tag]` there named an unknown tag and ended every run before it started."""
    from agent.debug_timing import extract_debug_directive
    from agent.fast_mode import extract_fast_directive
    from agent.provider_config import extract_tag_directive

    text, debug = extract_debug_directive(maintenance.prompt(_ts(2026, 12, 21, 15)))
    text, fast = extract_fast_directive(text)
    text, tag, error = extract_tag_directive(text, "UADMIN1")
    assert (debug, fast, tag, error) == (False, False, None, None)
    assert "so `[!WITH:tag]` keeps working" in text  # what the model reads


def test_two_starts_at_once_start_one_run(monkeypatch):
    """The scheduler's tick and App Home's button can call start() together: the check and
    the set of `_running` are one step."""
    import threading

    class SlowEvent(threading.Event):  # lets the other thread run between is_set() and set()
        def is_set(self):
            value = super().is_set()
            try:
                barrier.wait(timeout=0.5)
            except threading.BrokenBarrierError:
                pass
            return value

    barrier = threading.Barrier(2)
    monkeypatch.setattr("agent.admin_alerts.MAINTAINER_ID", "U0MAINT001")
    monkeypatch.setattr(maintenance, "_running", SlowEvent())
    runs = []
    monkeypatch.setattr(maintenance, "_run", lambda reason: runs.append(reason))
    results = []
    threads = [threading.Thread(target=lambda r=r: results.append(maintenance.start(reason=r)))
               for r in ("scheduled", "run now")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    deadline = threading.Event()
    deadline.wait(0.2)  # the started run's own thread
    assert len(runs) == 1 and sorted(results) == ["A maintenance run is already going.",
                                                  "Maintenance run started in your DM."]


# --- who can use the tools -----------------------------------------------------------------

@pytest.mark.parametrize("tool,args", [
    (tools.maintenance_read_feedback, ()),
    (tools.maintenance_list_conversations, ()),
    (tools.maintenance_read_conversation, ("x",)),
    (tools.maintenance_provider_probes, ()),
    (tools.maintenance_provider_models, ("hcai",)),
    (tools.maintenance_try_model, ("hcai", "m")),
])
def test_every_tool_refuses_outside_a_maintenance_run(tool, args):
    result = tool(_ctx(maintenance_run=False), *args)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    assert result == tools.REFUSAL


def test_try_model_awaits_the_probe(monkeypatch):
    """Called from inside the maintenance run, a sync Agent.run_sync is rejected by
    pydantic_ai (it would deadlock the run's event loop), so the tool is async and awaits
    Agent.run; the tools it gives the probe must actually be called."""
    import importlib

    import pydantic_ai

    from agent import provider_config

    agent_mod = importlib.import_module("agent.agent")  # `agent.agent` in the package is the Agent itself

    seen = {}

    class Usage:
        input_tokens = 7

    class Result:
        output = "42 DONE"

        def usage(self):
            return Usage()

    class FakeAgent:
        def __init__(self, model, tools=None, instructions=None):
            self.tools = tools or []
            seen["model"] = model
            seen["tools"] = [t.__name__ for t in self.tools]
            seen["instructions"] = len(instructions or "")

        async def run(self, prompt, model_settings=None):
            seen["prompt"] = prompt
            seen["timeout"] = (model_settings or {}).get("timeout")
            add, shout = self.tools
            seen["results"] = [add(17, 25), shout("done")]
            return Result()

        def run_sync(self, *a, **k):
            raise AssertionError("run_sync cannot be used inside an agent run")

    monkeypatch.setattr(pydantic_ai, "Agent", FakeAgent)
    monkeypatch.setattr(tools, "_provider", lambda provider_id: {
        "id": provider_id, "api_url": "https://example.invalid/v1", "api_key_env_var_name": "TEST_KEY",
    })
    monkeypatch.setattr(provider_config, "provider_api_key", lambda pconf: "not-a-real-key")
    monkeypatch.setattr(agent_mod, "chain_model", lambda config: ("model", config["model"]))
    monkeypatch.setattr(agent_mod, "with_ignored_upstreams", lambda config, settings: settings)

    out = asyncio.run(tools.maintenance_try_model(_ctx(), "hcai", "deepseek/deepseek-v4-flash-0731"))
    assert out.startswith("OK ") and "tools called: ['add', 'shout']" in out and "input tokens 7" in out
    assert seen["model"] == ("model", "deepseek/deepseek-v4-flash-0731")
    assert seen["tools"] == ["add", "shout"] and seen["instructions"] > 1000 and seen["timeout"] == 120
    assert "17+25" in seen["prompt"] and seen["results"] == [42, "DONE"]


def test_code_mode_never_offers_them():
    from agent.agent import CODE_MODE_EXCLUDED_TOOLS

    assert tools.TOOL_NAMES <= CODE_MODE_EXCLUDED_TOOLS


# --- what they show ------------------------------------------------------------------------

def test_feedback_is_shown_with_secrets_redacted(monkeypatch):
    from agent import feedback_store

    monkeypatch.setattr(feedback_store, "FEEDBACK_FILE", "unused")
    monkeypatch.setattr(feedback_store, "_load", lambda: {
        "C1:1.1:U1": {"created_at": 1.0, "rating": "bad", "user_id": "U1", "channel_id": "C1",
                      "comment": "it printed sk-live-SECRETVALUE123", "response_text": "here you go"},
    })
    monkeypatch.setattr("agent.tool_groups.maintenance.redact",
                        lambda text: text.replace("sk-live-SECRETVALUE123", "***"))
    out = tools.maintenance_read_feedback(_ctx())
    assert "bad · from U1 in C1" in out and "comment: it printed ***" in out and "rated reply: here you go" in out


def test_feedback_leaves_out_the_rated_reply_from_a_no_agent_reads_channel(tmp_path, monkeypatch):
    from agent import feedback_store, rfc_tags

    monkeypatch.setattr(feedback_store, "FEEDBACK_FILE", str(tmp_path / "feedback.json"))
    rfc_tags.TEST_CHANNELS["C0SHUT0001"] = {"topic": {"value": "!--no-agent-reads--!"}}
    feedback_store.record_rating("C0SHUT0001", "1.2", "U0BOB0001", "bad", thread_ts="1.0",
                                 response_text="the quiet channel's plans")
    feedback_store.add_comment("C0SHUT0001", "1.2", "U0BOB0001", "bad", "too long")
    feedback_store.record_rating("C0OPEN0001", "2.2", "U0BOB0001", "good", response_text="the open reply")

    out = tools.maintenance_read_feedback(_ctx())
    assert "quiet channel's plans" not in out
    assert "bad · from U0BOB0001 in C0SHUT0001" in out and "comment: too long" in out
    assert "rated reply: the open reply" in out


def _write_log(root, channel_id, text):
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    from thread_context.training_log import ConversationTraceStore

    turn = [ModelRequest(parts=[UserPromptPart(content=f"U0LILY0001 (Lily):\n{text}")]),
            ModelResponse(parts=[TextPart(content="on it")])]
    ConversationTraceStore(str(root / "conversation_logs")).write(channel_id, "1.1", turn, [])


def test_conversations_are_listed_and_read_except_from_no_agent_reads_channels(tmp_path, monkeypatch):
    from agent import rfc_tags

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tools, "_scan_cache", {"at": 0.0, "summaries": []})
    _write_log(tmp_path, "C0OPEN0001", "please fix the build")
    _write_log(tmp_path, "C0SHUT0001", "secret channel talk")
    rfc_tags.TEST_CHANNELS["C0SHUT0001"] = {"topic": {"value": "!--no-agent-reads--!"}}

    listing = tools.maintenance_list_conversations(_ctx(), days=0)
    assert "please fix the build" in listing and "secret channel talk" not in listing
    conversation_id = listing.split("id `")[1].split("`")[0]
    assert conversation_id.startswith("conversation_logs/")
    _write_log(tmp_path, "C0OPEN0002", "what's for lunch")
    tools._scan_cache["at"] = 0.0
    searched = tools.maintenance_list_conversations(_ctx(), days=0, query="FIX THE BUILD")
    assert "please fix the build" in searched and "lunch" not in searched
    assert "please fix the build" in tools.maintenance_read_conversation(_ctx(), conversation_id)

    shut = next(s for s in tools._summaries() if s["channel_id"] == "C0SHUT0001")
    assert "no-agent-reads" in tools.maintenance_read_conversation(_ctx(), shut["key"])


def test_the_last_three_probes_are_kept_redacted(monkeypatch):
    from agent import provider_probe

    monkeypatch.setattr(provider_probe, "redact", lambda text: text.replace("hunter2", "***"))
    for i in range(4):
        provider_probe.record_probe_run([("hcai_0", i % 2 == 0, "HCAI DeepSeek", 1.0, f"run {i} key=hunter2")])
    runs = provider_probe.recent_probe_runs()
    assert [r["results"][0]["detail"] for r in runs] == ["run 1 key=***", "run 2 key=***", "run 3 key=***"]
    out = tools.maintenance_provider_probes(_ctx())
    assert out.count("## Probe at") == 3 and "FAILED" in out and "hunter2" not in out
