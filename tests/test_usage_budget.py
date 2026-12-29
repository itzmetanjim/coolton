"""agent.usage_budget: per-person daily token and sandbox budgets."""

from types import SimpleNamespace

import pytest
from pydantic_ai.usage import RunUsage

from agent import admin_alerts, usage_budget as ub


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ub, "BUDGET_FILE", str(tmp_path / "usage_budget.json"))
    monkeypatch.setattr(admin_alerts, "ADMIN_USER_IDS", ("UADMIN",))
    monkeypatch.setenv("COOLTON_DAILY_TOKEN_BUDGET", "1000")
    monkeypatch.setenv("COOLTON_DAILY_SANDBOX_MINUTES", "10")
    monkeypatch.setattr("agent.byok_store.get_text_endpoint_id", lambda uid: None)
    ub._sandbox_payer.clear()
    ub._running_since.clear()


def deps(user="U1", on_behalf_of=""):
    return SimpleNamespace(user_id=user, on_behalf_of=on_behalf_of, channel_id="C1", thread_ts="1.1")


def test_cache_reads_count_a_tenth():
    usage = RunUsage(input_tokens=1000, cache_read_tokens=800, output_tokens=50)
    assert ub.weighted_tokens(usage) == 200 + 80 + 50


def test_a_turn_over_the_token_budget_is_refused_until_tomorrow():
    ub.record_tokens(deps(), RunUsage(input_tokens=600, output_tokens=0), "hcai")
    ub.check_turn(deps())  # 600 of 1000: fine
    ub.record_tokens(deps(), RunUsage(input_tokens=500), "hcai")
    with pytest.raises(ub.OverBudget, match="1,000 tokens"):
        ub.check_turn(deps())
    ub.check_turn(deps("U2"))  # someone else is unaffected


def test_own_models_admins_and_automated_runs_are_not_limited(monkeypatch):
    ub.record_tokens(deps(), RunUsage(input_tokens=5000), "byok")
    ub.check_turn(deps())  # BYOK tokens weren't counted

    ub.record_tokens(deps("UADMIN"), RunUsage(input_tokens=5000), "hcai")
    ub.check_turn(deps("UADMIN"))
    ub.check_turn(deps("AUTOMATED"))

    ub.record_tokens(deps(), RunUsage(input_tokens=5000), "hcai")
    monkeypatch.setattr("agent.byok_store.get_text_endpoint_id", lambda uid: "ep1")
    over = deps()
    ub.check_turn(over)  # over, but their own model answers, and only it
    assert over.byok_only


def test_over_budget_with_byok_never_runs_on_cooltons_providers(monkeypatch):
    """Having an endpoint let an over-budget person's turn fall through to coolton's
    providers: a failing endpoint fell through, and [!WITH:tag] left BYOK out entirely."""
    import importlib

    agent_mod = importlib.import_module("agent.agent")
    ub.record_tokens(deps(), RunUsage(input_tokens=5000), "hcai")
    monkeypatch.setattr("agent.byok_store.get_text_endpoint_id", lambda uid: "ep1")

    tagged = SimpleNamespace(**vars(deps()), provider_tag_filter="luna")
    with pytest.raises(ub.OverBudget, match="WITH"):
        ub.check_turn(tagged)
    # An automated run for them (a watch, a PR wake, notes) has no BYOK of theirs in its chain.
    with pytest.raises(ub.OverBudget):
        ub.check_turn(deps("AUTOMATED", on_behalf_of="U1"))

    order = [("byok", {"model": "mine"}), ("hcai_0", {"model": "luna"}), ("openrouter_0", {"model": "x"})]
    monkeypatch.setattr(agent_mod.provider_config, "build_provider_order", lambda user_id=None, tag=None: list(order))
    assert agent_mod._resolve_provider_order("U1", byok_only=True) == [("byok", {"model": "mine"})]
    assert [n for n, _ in agent_mod._resolve_provider_order("U1")] == ["byok", "hcai_0", "openrouter_0"]
    monkeypatch.setattr(agent_mod.provider_config, "build_provider_order", lambda user_id=None, tag=None: order[1:])
    with pytest.raises(ub.OverBudget):
        agent_mod._resolve_provider_order("U1", byok_only=True)


def test_a_scheduled_task_uses_the_budget_of_the_person_it_runs_for():
    ub.record_tokens(deps("AUTOMATED", on_behalf_of="U7"), RunUsage(input_tokens=2000), "hcai")
    with pytest.raises(ub.OverBudget):
        ub.check_turn(deps("U7"))


def test_yesterdays_usage_is_forgotten(monkeypatch):
    ub.record_tokens(deps(), RunUsage(input_tokens=5000), "hcai")
    monkeypatch.setattr(ub, "_today", lambda: "2099-01-01")
    ub.check_turn(deps())
    assert ub.summary("U1")["tokens"] == 0


def test_sandbox_time_is_charged_to_the_payer_and_then_refused(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ub.time, "monotonic", lambda: clock[0])
    ub.set_sandbox_payer("C1", "1.1", "U1")
    ub.sandbox_started("C1", "1.1")
    clock[0] += 9 * 60
    ub.sandbox_started("C1", "1.1")  # already running: keeps the first start
    ub.sandbox_stopped("C1", "1.1")
    assert ub.summary("U1")["sandbox_minutes"] == 9.0
    assert ub.sandbox_refusal("U1") == ""
    ub.sandbox_started("C1", "1.1")
    clock[0] += 2 * 60
    ub.sandbox_stopped("C1", "1.1")
    assert "10 minutes" in ub.sandbox_refusal("U1")


def test_starting_a_sandbox_is_refused_when_the_payer_is_out_but_a_running_one_continues(monkeypatch):
    from agent import sandbox_helpers

    made = []
    monkeypatch.setattr(sandbox_helpers, "_get_or_create_sandbox", lambda c, t, create=True: made.append(1) or ("sb", {}))
    ub.record_sandbox("U1", 11 * 60)
    ub.set_sandbox_payer("C1", "1.1", "U1")
    with pytest.raises(RuntimeError, match="sandbox time"):
        sandbox_helpers.get_or_create_sandbox("C1", "1.1")
    assert made == []

    sandbox_helpers._running.add(("C1", "1.1"))
    try:
        assert sandbox_helpers.get_or_create_sandbox("C1", "1.1") == ("sb", {})
    finally:
        sandbox_helpers._running.discard(("C1", "1.1"))


def test_the_summary_text_shows_use_against_the_budget():
    ub.record_tokens(deps(), RunUsage(input_tokens=250), "hcai")
    text = ub.summary_text("U1")
    assert "250 of 1,000" in text and "0 of 10" in text
    assert "no daily limit" in ub.summary_text("UADMIN")


def test_voice_clip_minutes_are_their_own_budget(monkeypatch):
    monkeypatch.setenv("COOLTON_DAILY_TRANSCRIBE_MINUTES", "2")
    ub.record_transcribe("U1", 90)

    assert "voice clip minutes: 1.5 of 2" in ub.summary_text("U1")
    assert ub.transcribe_refusal("U1", 30) == ""  # exactly at the limit is fine
    assert "budget" in ub.transcribe_refusal("U1", 31)
    assert ub.used("U1")["tokens"] == 0 and ub.used("U1")["sandbox_seconds"] == 0
    assert ub.transcribe_refusal("UADMIN", 10_000) == ""


def test_the_turn_error_text_passes_the_budget_message_through():
    from agent import turn_errors

    assert turn_errors.user_text(ub.OverBudget("you've used today's budget")) == ":hourglass: you've used today's budget"


def _sandbox_turns(monkeypatch):
    """A fake clock and sandbox, through the real get_or_create_sandbox and pause."""
    from unittest.mock import MagicMock

    from agent import sandbox_helpers

    clock = [1000.0]
    monkeypatch.setattr(ub.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sandbox_helpers, "_running", set())
    sandbox = MagicMock()
    monkeypatch.setattr(sandbox_helpers, "_get_or_create_sandbox", lambda c, t, create=True: (sandbox, {}))
    ub.set_sandbox_payer("C1", "1.1", "U1")
    return clock, sandbox, sandbox_helpers


def test_a_sandbox_whose_pause_failed_is_charged_only_until_e2b_paused_it(monkeypatch):
    clock, sandbox, sandbox_helpers = _sandbox_turns(monkeypatch)

    sandbox_helpers.get_or_create_sandbox("C1", "1.1")
    clock[0] += 60
    sandbox.pause.side_effect = RuntimeError("E2B 502")
    sandbox_helpers.pause_if_idle("C1", "1.1", sandbox)  # fails; E2B pauses it an hour later

    clock[0] += 48 * 3600  # used again two days later, for a minute
    sandbox.pause.side_effect = None
    sandbox_helpers.get_or_create_sandbox("C1", "1.1")
    clock[0] += 60
    sandbox_helpers.pause_if_idle("C1", "1.1", sandbox)

    # It ran until E2B paused it, an hour after it was last connected to, then a minute.
    assert ub.used("U1")["sandbox_seconds"] == sandbox_helpers.SANDBOX_TIMEOUT_SECONDS + 60


def test_a_lapsed_sandbox_is_started_again_only_within_the_payers_budget(monkeypatch):
    clock, sandbox, sandbox_helpers = _sandbox_turns(monkeypatch)
    sandbox_helpers.get_or_create_sandbox("C1", "1.1")
    sandbox.pause.side_effect = RuntimeError("E2B 502")
    sandbox_helpers.pause_if_idle("C1", "1.1", sandbox)
    clock[0] += 2 * 3600
    ub.record_sandbox("U1", 11 * 60)  # out of sandbox time meanwhile

    with pytest.raises(RuntimeError, match="sandbox time"):
        sandbox_helpers.get_or_create_sandbox("C1", "1.1")


def test_a_killed_sandbox_stops_being_charged(monkeypatch):
    clock, sandbox, sandbox_helpers = _sandbox_turns(monkeypatch)
    monkeypatch.setattr(sandbox_helpers, "get_thread_sandbox_id", lambda c, t: "sbx1")
    monkeypatch.setattr(sandbox_helpers, "connect_sandbox", lambda sid: sandbox)
    monkeypatch.setattr(sandbox_helpers, "delete_thread_sandbox_id", lambda c, t: None)
    monkeypatch.setattr(sandbox_helpers, "_forget_proxy_tokens", lambda sid: None)

    sandbox_helpers.get_or_create_sandbox("C1", "1.1")
    clock[0] += 120
    sandbox_helpers.kill_thread_sandbox("C1", "1.1")
    clock[0] += 5 * 3600
    sandbox_helpers.get_or_create_sandbox("C1", "1.1")  # a new one, later
    clock[0] += 60
    sandbox_helpers.pause_if_idle("C1", "1.1", sandbox)

    assert ub.used("U1")["sandbox_seconds"] == 180

def test_an_over_budget_summary_never_falls_back_to_cooltons_model(monkeypatch):
    """A handoff brief or observation for a byok_only run whose own model fails must not
    be retried on coolton's providers."""
    from agent import observational_memory

    def failing_subagent(target, task, deps):
        raise ub.OverBudget("your own model couldn't be loaded")

    called = []
    monkeypatch.setattr("agent.subagents.run_subagent", failing_subagent)
    monkeypatch.setattr("pydantic_ai.direct.model_request_sync", lambda *a, **k: called.append(a))
    monkeypatch.setattr("agent.provider_config.get_model_from_config", lambda: "coolton-model")

    assert observational_memory._ask("summarize", SimpleNamespace(byok_only=True)) == ""
    assert called == []
