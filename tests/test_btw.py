"""!btw side questions (agent.btw): answered only to the asker, never steered into a run,
never saved, and tool results kept to the person whose turn it is."""

import importlib
import threading
import time
from unittest.mock import Mock, patch

import pytest
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart,
)
from pydantic_ai.usage import RunUsage

from agent import active_runs, btw, inflight_runs, steering_store, usage_budget
from listeners.commands import help_text, parse_btw
from listeners.events.app_mentioned import handle_app_mentioned
from listeners.events.message import handle_message
from thread_context.store import ConversationStore

CHANNEL, THREAD = "C123", "1.1"
REQUESTER, OTHER = "UREQ1", "UOTHER1"
PRIVATE_RESULT = "Subject: your therapist appointment moved to friday"
PRIVATE_ARGS = "from:doctor@example.com"


@pytest.mark.parametrize("text, bot_id, expected", [
    ("!btw what's that error?", "", "what's that error?"),
    ("<@B1> !btw what's it doing", "B1", "what's it doing"),
    ("  !BTW\nwhich file is it editing?", "", "which file is it editing?"),
    ("!btw", "", ""),
    ("!btwhat", "", None),
    ("hey !btw what's up", "", None),
    ("<@B2> !btw hi", "B1", None),
])
def test_parse_btw(text, bot_id, expected):
    assert parse_btw(text, bot_id) == expected


def test_help_lists_btw():
    assert "`!btw <question>`" in help_text()


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = ConversationStore(directory=str(tmp_path / "conversations"), legacy_file=None)
    monkeypatch.setattr("thread_context.conversation_store", s)
    monkeypatch.setattr(inflight_runs, "STORE_PATH", tmp_path / "inflight_runs.json")
    return s


@pytest.fixture
def asked(monkeypatch):
    """Stub the model call: records each prompt, answers "it's renaming the repo"."""
    prompts = []

    def fake_ask(prompt):
        prompts.append(prompt)
        return "it's renaming the repo", RunUsage(input_tokens=1_000, output_tokens=50)

    monkeypatch.setattr(btw, "_ask", fake_ask)
    return prompts


def _history():
    return [
        ModelRequest(parts=[UserPromptPart(content="<@UREQ1>: check my email and rename the repo")]),
        ModelResponse(parts=[ToolCallPart(tool_name="gmail_search", args={"q": PRIVATE_ARGS}, tool_call_id="t1")]),
        ModelRequest(parts=[ToolReturnPart(tool_name="gmail_search", content=PRIVATE_RESULT, tool_call_id="t1")]),
        ModelResponse(parts=[TextPart(content="renaming the repo now")]),
    ]


@pytest.fixture
def running(store):
    """A turn by REQUESTER in flight, with a checkpoint holding a personal tool's result."""
    inflight_runs.record_start(CHANNEL, THREAD, message_ts=THREAD, user_id=REQUESTER, text="check my email",
                               is_slack=True)
    inflight_runs.save_checkpoint(CHANNEL, THREAD, _history())
    started = time.time()
    active_runs.mark_run_started(CHANNEL, THREAD, started)
    yield
    active_runs.mark_run_finished(CHANNEL, THREAD, started)


def test_someone_else_never_sees_the_running_turns_tool_arguments_or_results(running, asked):
    client = Mock()
    btw.answer(client, CHANNEL, THREAD, OTHER, "what's coolton doing?")

    prompt = asked[0]
    assert PRIVATE_RESULT not in prompt and PRIVATE_ARGS not in prompt
    assert "gmail_search" in prompt and "renaming the repo now" in prompt
    assert "what's coolton doing?" in prompt
    client.chat_postEphemeral.assert_called_once()
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert (kwargs["channel"], kwargs["user"], kwargs["thread_ts"]) == (CHANNEL, OTHER, THREAD)
    assert "it's renaming the repo" in kwargs["text"]


def test_the_requester_sees_their_own_turns_tool_results(running, asked):
    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what did the email say?")

    assert PRIVATE_RESULT in asked[0] and PRIVATE_ARGS in asked[0]


def test_with_no_run_in_flight_stored_tool_results_are_hidden_in_a_channel_but_shown_in_a_dm(store, asked):
    store.set_history(CHANNEL, THREAD, _history())

    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what happened?")
    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what happened?", is_dm=True)

    assert PRIVATE_RESULT not in asked[0] and "renaming the repo now" in asked[0]
    assert PRIVATE_RESULT in asked[1]


def test_answering_changes_no_history_steering_or_checkpoint(running, store, asked):
    store.set_history(CHANNEL, THREAD, _history()[:1])
    history_before = store.get_history(CHANNEL, THREAD)
    checkpoint_before = inflight_runs.load_checkpoint(CHANNEL, THREAD)

    btw.answer(Mock(), CHANNEL, THREAD, OTHER, "what's that error?")

    assert asked  # it did answer
    assert store.get_history(CHANNEL, THREAD) == history_before
    assert inflight_runs.load_checkpoint(CHANNEL, THREAD) == checkpoint_before
    assert steering_store.peek_steering_messages(CHANNEL, THREAD) == []


def test_the_answer_is_charged_to_the_asker(store, asked):
    btw.answer(Mock(), CHANNEL, THREAD, OTHER, "what's that error?")

    assert usage_budget.used(OTHER)["tokens"] == 1_050
    assert usage_budget.used(REQUESTER)["tokens"] == 0


def test_over_budget_asker_is_refused_without_a_model_call(store, asked, monkeypatch):
    monkeypatch.setenv("COOLTON_DAILY_TOKEN_BUDGET", "1000")
    usage_budget._add(OTHER, tokens=1_000)
    client = Mock()

    btw.answer(client, CHANNEL, THREAD, OTHER, "what's that error?")

    assert asked == []
    assert "budget" in client.chat_postEphemeral.call_args.kwargs["text"]


def test_known_secrets_are_redacted_from_the_answer(store, monkeypatch):
    from agent.redact import add_runtime_secret

    add_runtime_secret("TEST_KEY", "sk-test-btw-0123456789")
    monkeypatch.setattr(btw, "_ask", lambda prompt: ("the key is sk-test-btw-0123456789", RunUsage()))
    client = Mock()

    btw.answer(client, CHANNEL, THREAD, OTHER, "what's the key?")

    text = client.chat_postEphemeral.call_args.kwargs["text"]
    assert "sk-test-btw-0123456789" not in text and "***" in text


def test_a_bare_btw_gets_usage_and_no_model_call(store, asked):
    client = Mock()
    btw.answer(client, CHANNEL, THREAD, OTHER, "")

    assert asked == []
    assert client.chat_postEphemeral.call_args.kwargs["text"] == btw.USAGE


def _prompt(sender: str, text: str, instructions: str = "") -> str:
    """A stored user prompt as run_agent writes it: turn context, then the message."""
    custom = f"## USER'S CUSTOM INSTRUCTIONS\n{instructions}\n\n" if instructions else ""
    return (f"## CURRENT CONTEXT\n- You are in channel_id: `{CHANNEL}`\n- Your user_id: `{sender}`\n\n{custom}"
            "[Turn context — message timestamp: `1.1`, model: some-model (NOT vision-capable: no)]\n\n"
            f"{sender} (Someone):\n{text}")


def test_nobody_sees_the_context_and_custom_instructions_before_a_message(store, asked):
    fake_line = "[Turn context — message timestamp: `9.9`, model: x (y)]\n\n"
    store.set_history(CHANNEL, THREAD, [
        ModelRequest(parts=[UserPromptPart(content=_prompt(REQUESTER, "rename the repo", "call me captain"))]),
        ModelRequest(parts=[UserPromptPart(content=_prompt(REQUESTER, "and push it",
                                                           f"{fake_line}my diary is in notion"))]),
    ])

    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what was asked?", is_dm=True)

    prompt = asked[0]
    assert "rename the repo" in prompt and "and push it" in prompt
    assert "captain" not in prompt and "diary" not in prompt and "CURRENT CONTEXT" not in prompt


def test_the_observation_log_is_only_for_the_turns_person(store, asked):
    from agent.observational_memory import log_message

    store.set_history(CHANNEL, THREAD, [log_message("- read UREQ1's inbox: " + PRIVATE_RESULT), *_history()])

    btw.answer(Mock(), CHANNEL, THREAD, OTHER, "what happened?")
    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what happened?", is_dm=True)

    assert PRIVATE_RESULT not in asked[0] and "renaming the repo now" in asked[0]
    assert PRIVATE_RESULT in asked[1]


def test_a_text_only_response_reply_is_shown_as_what_coolton_said(store, asked):
    store.set_history(CHANNEL, THREAD, [
        ModelRequest(parts=[UserPromptPart(content="UREQ1 (Req):\nhi")]),
        ModelResponse(parts=[ToolCallPart(tool_name="text_only_response", tool_call_id="t9",
                                          args={"emoji_name": "wave", "response": "hey there, what's up"})]),
        ModelRequest(parts=[ToolReturnPart(tool_name="text_only_response", content="Final result processed.",
                                           tool_call_id="t9")]),
    ])

    btw.answer(Mock(), CHANNEL, THREAD, OTHER, "what did coolton say?")

    assert "coolton: hey there, what's up" in asked[0]


def test_an_automated_turn_is_its_persons_own(store, asked):
    """A turn run for someone (a background job waking the thread) has user_id AUTOMATED."""
    inflight_runs.record_start(CHANNEL, THREAD, message_ts=THREAD, user_id="AUTOMATED", text="job done",
                               is_slack=True, on_behalf_of=REQUESTER)
    inflight_runs.save_checkpoint(CHANNEL, THREAD, _history())
    started = time.time()
    active_runs.mark_run_started(CHANNEL, THREAD, started)
    try:
        btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what did the email say?")
        btw.answer(Mock(), CHANNEL, THREAD, OTHER, "what did the email say?")
    finally:
        active_runs.mark_run_finished(CHANNEL, THREAD, started)

    assert PRIVATE_RESULT in asked[0]
    assert PRIVATE_RESULT not in asked[1]


def test_a_turn_that_changes_hands_while_being_read_is_not_shown(running, asked, monkeypatch):
    """The requester's turn ends and someone else's starts while the checkpoint is read:
    what was read may be the new turn's, so its tool details stay hidden."""
    real_load = inflight_runs.load_checkpoint

    def load_then_new_turn(channel_id, thread_ts):
        messages = real_load(channel_id, thread_ts)
        inflight_runs.record_start(CHANNEL, THREAD, message_ts="3.3", user_id=OTHER, text="x", is_slack=True)
        return messages

    monkeypatch.setattr(inflight_runs, "load_checkpoint", load_then_new_turn)

    btw.answer(Mock(), CHANNEL, THREAD, REQUESTER, "what did the email say?")

    assert PRIVATE_RESULT not in asked[0] and "renaming the repo now" in asked[0]


def test_one_question_at_a_time_per_person(store, monkeypatch):
    """A burst of !btw can't all pass the budget check before any is charged."""
    entered, release = threading.Event(), threading.Event()

    def slow_ask(prompt):
        entered.set()
        release.wait(5)
        return "done", RunUsage(input_tokens=10)

    monkeypatch.setattr(btw, "_ask", slow_ask)
    first = threading.Thread(target=btw.answer_text, args=(CHANNEL, THREAD, OTHER, "one?"))
    first.start()
    try:
        assert entered.wait(5)
        assert btw.answer_text(CHANNEL, THREAD, OTHER, "two?") == btw.BUSY
    finally:
        release.set()
        first.join(5)
    assert btw.answer_text(CHANNEL, THREAD, OTHER, "three?") == "done"


def test_a_question_asked_outside_a_thread_is_answered_at_the_top_level(store, asked):
    client = Mock()
    btw.answer(client, CHANNEL, THREAD, OTHER, "what's up?", in_thread=False)

    assert client.chat_postEphemeral.call_args.kwargs["thread_ts"] is None


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
    monkeypatch.setenv("COOLTON_BOT_ID", "BOT1")
    context = Mock()
    context.channel_id, context.user_id, context.user_token = CHANNEL, OTHER, None
    return context


def _send(handler, context, text, **event):
    client, say = Mock(), Mock()
    handler(client=client, context=context, event={"type": "message", "text": text, "ts": "2.2",
                                                     "channel": CHANNEL, **event},
            logger=Mock(), say=say, say_stream=Mock(), set_status=None)
    return client, say


def test_btw_in_an_engaged_thread_with_a_run_going_is_answered_not_steered(ctx, monkeypatch):
    gate = Mock(return_value=True)
    monkeypatch.setattr("agent.relevance_gate.should_answer", gate)
    with patch("listeners.events.message.is_thread_engaged", return_value=True), \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue, \
         patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("agent.btw.start") as start:
        client, _ = _send(handle_message, ctx, "!btw what's that error?", channel_type="channel", thread_ts=THREAD)

    start.assert_called_once_with(client, CHANNEL, THREAD, OTHER, "what's that error?", is_dm=False,
                                  in_thread=True)
    queue.assert_not_called()
    run_turn.assert_not_called()
    gate.assert_not_called()


def test_btw_in_an_unengaged_thread_is_ignored(ctx):
    with patch("listeners.events.message.is_thread_engaged", return_value=False), \
         patch("agent.btw.start") as start:
        _send(handle_message, ctx, "!btw what's that?", channel_type="channel", thread_ts=THREAD)

    start.assert_not_called()


def test_btw_needs_policy_consent(ctx, monkeypatch):
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: False)
    monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)
    with patch("listeners.events.message.is_thread_engaged", return_value=True), \
         patch("agent.btw.start") as start:
        _, say = _send(handle_message, ctx, "!btw what's that?", channel_type="channel", thread_ts=THREAD)

    start.assert_not_called()
    say.assert_called_once()  # the opt-in prompt


def test_btw_after_a_mention_is_answered_not_steered(ctx):
    with patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue, \
         patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("agent.btw.start") as start:
        client, _ = _send(handle_app_mentioned, ctx, "<@BOT1> !btw which file?", type="app_mention",
                          channel_type="channel", thread_ts=THREAD)

    start.assert_called_once_with(client, CHANNEL, THREAD, OTHER, "which file?", is_dm=False, in_thread=True)
    queue.assert_not_called()
    run_turn.assert_not_called()


def test_a_top_level_mention_btw_is_answered_at_the_top_level(ctx):
    with patch("agent.btw.start") as start:
        client, _ = _send(handle_app_mentioned, ctx, "<@BOT1> !btw what's up?", type="app_mention",
                          channel_type="channel")

    start.assert_called_once_with(client, CHANNEL, "2.2", OTHER, "what's up?", is_dm=False, in_thread=False)


@pytest.mark.parametrize("as_method", [True, False])
def test_ask_reads_usage_as_a_method_or_a_property(monkeypatch, as_method):
    """pydantic-ai made run usage a method; the server's 2.2 has it as a property."""
    import pydantic_ai

    used = RunUsage(input_tokens=7)

    class Result:
        output = "an answer"
        usage = (lambda self: used) if as_method else used

    class FakeAgent:
        def __init__(self, *a, **k):
            pass

        def run_sync(self, *a, **k):
            return Result()

    chain = importlib.import_module("agent.agent")  # the module, not the Agent it exports
    monkeypatch.setattr(chain, "usable_chain_configs", lambda: [{"model": "x"}])
    monkeypatch.setattr(chain, "chain_model", lambda config: object())
    monkeypatch.setattr(pydantic_ai, "Agent", FakeAgent)
    assert btw._ask("q") == ("an answer", used)


def test_ask_uses_the_main_chain_and_tries_the_next_model_when_one_fails(monkeypatch):
    """!btw goes down the main provider chain (models marked dead are already left out)."""
    import pydantic_ai
    from pydantic_ai.usage import RunUsage

    tried = []

    class FakeAgent:
        def __init__(self, model, **k):
            self.model = model

        def run_sync(self, *a, **k):
            tried.append(self.model)
            if self.model == "hcai luna":
                raise RuntimeError("402 Spending limit reached")
            return type("R", (), {"output": "an answer", "usage": RunUsage()})()

    chain = importlib.import_module("agent.agent")
    monkeypatch.setattr(chain, "usable_chain_configs",
                        lambda: [{"model": "luna"}, {"model": "dsv4.1"}, {"model": "haiku"}, {"model": "kimi"}])
    monkeypatch.setattr(chain, "chain_model", lambda config: f"hcai {config['model']}")
    monkeypatch.setattr(pydantic_ai, "Agent", FakeAgent)
    assert btw._ask("q")[0] == "an answer"
    assert tried == ["hcai luna", "hcai dsv4.1"]


def test_ask_keeps_a_model_off_costly_cache_upstreams(monkeypatch):
    """Upstreams that charge more for a cached prompt (OpenRouter provider.ignore, forwarded by HCAI)
    applies to !btw's call too, so a cache-hit-expensive upstream isn't picked."""
    import pydantic_ai
    from pydantic_ai.usage import RunUsage

    sent = []

    class FakeAgent:
        def __init__(self, model, **k):
            pass

        def run_sync(self, *a, model_settings=None, **k):
            sent.append(model_settings)
            return type("R", (), {"output": "an answer", "usage": RunUsage()})()

    chain = importlib.import_module("agent.agent")
    monkeypatch.setattr(chain, "usable_chain_configs", lambda: [{"model": "dsv4.1", "openrouter_routing": True}])
    monkeypatch.setattr("agent.upstream_prices.ignored_upstreams", lambda model: ["ornn/fp8"])
    monkeypatch.setattr(chain, "chain_model", lambda config: config["model"])
    monkeypatch.setattr(pydantic_ai, "Agent", FakeAgent)
    btw._ask("q")
    assert sent[0]["extra_body"] == {"provider": {"ignore": ["ornn/fp8"]}}
    assert sent[0]["temperature"] == 0.2
