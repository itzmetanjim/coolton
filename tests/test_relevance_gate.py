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
