"""agent.relevance_gate: whether a message in a followed thread is meant for coolton."""

from unittest.mock import Mock

import pytest

from agent import relevance_gate as gate

BOT = "UBOT"


def client_with(messages):
    client = Mock()
    client.conversations_replies.return_value = {"messages": messages}
    return client


def msg(ts, user, text, bot=False):
    m = {"ts": ts, "user": user, "text": text}
    if bot:
        m["bot_id"] = "B1"
    return m


@pytest.fixture
def asked(monkeypatch):
    calls = []

    def fake(transcript, user_id, text):
        calls.append(transcript)
        return calls_result[0]

    calls_result = [True]
    monkeypatch.setattr(gate, "_ask_model", fake)
    return calls, calls_result


def test_people_talking_among_themselves_is_not_answered(asked):
    calls, result = asked
    result[0] = False
    thread = [msg("1", "U1", "can coolton fix the build?"), msg("2", BOT, "done, pushed the fix", bot=True),
              msg("3", "U2", "nice, U1 are you coming to the call?"), msg("4", "U1", "yeah in 5")]
    assert gate.should_answer(client_with(thread), "C1", "1", "4", "U1", "yeah in 5", BOT) is False
    assert "[coolton] done, pushed the fix" in calls[0] and "[U2]" in calls[0]


def test_obvious_cases_skip_the_model(asked):
    calls, result = asked
    result[0] = False
    one_to_one = [msg("1", "U1", "fix the build"), msg("2", BOT, "which branch?", bot=True), msg("3", "U1", "main")]
    assert gate.should_answer(client_with(one_to_one), "C1", "1", "3", "U1", "main", BOT) is True
    group = [msg("1", "U1", "a"), msg("2", "U2", "b"), msg("3", "U1", "c")]
    assert gate.should_answer(client_with(group), "C1", "1", "3", "U1", "ok Coolton, do it", BOT) is True
    assert calls == []


def test_failures_and_no_small_model_mean_answering(asked, monkeypatch):
    calls, result = asked
    result[0] = None  # no small model available
    group = [msg("1", "U1", "a"), msg("2", "U2", "b"), msg("3", "U1", "c")]
    assert gate.should_answer(client_with(group), "C1", "1", "3", "U1", "c", BOT) is True
    broken = Mock()
    broken.conversations_replies.side_effect = RuntimeError("slack down")
    assert gate.should_answer(broken, "C1", "1", "3", "U1", "c", BOT) is True


def test_it_can_be_turned_off(asked, monkeypatch):
    calls, result = asked
    result[0] = False
    monkeypatch.setenv("COOLTON_RELEVANCE_GATE", "0")
    group = [msg("1", "U1", "a"), msg("2", "U2", "b")]
    assert gate.should_answer(client_with(group), "C1", "1", "3", "U1", "c", BOT) is True
    assert calls == []


HCAI_PRELOAD = ("hcai_0", {"model": "openai/gpt-oss-20b", "base_url": "https://ai.hackclub.com/proxy/v1",
                           "api_key": "k", "openrouter_routing": True})


def fake_small_model(monkeypatch, output):
    """The preload model as providers.json has it (a bare name behind HCAI's base_url),
    with Agent.run_sync faked so only the model building is real."""
    from types import SimpleNamespace

    from pydantic_ai import Agent

    from agent import tool_preload, upstream_prices

    monkeypatch.setattr(tool_preload, "_usable_llm", lambda: HCAI_PRELOAD)
    monkeypatch.setattr(upstream_prices, "_fetch", lambda slug, timeout: ["Pricey"])
    runs = []

    def run_sync(self, prompt, **kwargs):
        runs.append((self.model, kwargs.get("model_settings") or {}))
        return SimpleNamespace(output=output)

    monkeypatch.setattr(Agent, "run_sync", run_sync)
    return runs


def test_the_small_model_behind_hcai_can_say_no(monkeypatch):
    from types import SimpleNamespace

    runs = fake_small_model(monkeypatch, SimpleNamespace(meant_for_coolton=False))
    group = [msg("1", "U1", "a"), msg("2", "U2", "b"), msg("3", "U1", "c")]
    assert gate.should_answer(client_with(group), "C1", "1", "4", "U2", "lol", BOT) is False
    model, settings = runs[0]
    assert "ai.hackclub.com" in str(model.client.base_url)
    assert settings["extra_body"]["provider"]["ignore"] == ["Pricey"]


def test_asides_and_side_questions_never_reach_the_small_model(asked, monkeypatch):
    monkeypatch.setenv("COOLTON_BOT_ID", BOT)
    calls, result = asked
    thread = [msg("1", "U1", "help with the deploy"), msg("2", BOT, "done", bot=True),
              msg("3", "U2", "## my salary is 123456"), msg("4", "U2", ";; also private"),
              msg("5", "U4", "aside ## a secret"), msg("6", "U2", f"<@{BOT}> !btw what's a deploy key"),
              msg("7", "U3", "ok what next")]
    gate.should_answer(client_with(thread), "C1", "1", "8", "U2", "and then?", BOT)
    assert "ok what next" in calls[0]
    for private in ("123456", "also private", "a secret", "deploy key"):
        assert private not in calls[0]


def test_a_long_thread_is_judged_on_its_latest_messages(asked):
    calls, result = asked
    pages = [{"messages": [msg("1", "U1", "start")] + [msg(f"1.{i:03d}", "U2", f"old {i}") for i in range(199)],
              "response_metadata": {"next_cursor": "c2"}},
             {"messages": [msg("1", "U1", "start"), msg("2.001", "U2", "recent one"),
                           msg("2.002", "U3", "recent two")]}]
    client = Mock()
    client.conversations_replies.side_effect = pages
    gate.should_answer(client, "C1", "1", "3", "U2", "so?", BOT)
    assert client.conversations_replies.call_args_list[1].kwargs["cursor"] == "c2"
    lines = calls[0].splitlines()
    assert lines[-2:] == ["[U2] recent one", "[U3] recent two"] and len(lines) == gate.RECENT_MESSAGES
    assert "start" not in calls[0]
