from unittest.mock import Mock

from pydantic_ai.messages import ModelResponse, UserPromptPart

from thread_context.thread_history import build_thread_context


def _client_with_messages(messages):
    client = Mock()
    client.conversations_replies.return_value = {"ok": True, "messages": messages, "response_metadata": {}}
    client.users_info.return_value = {"ok": True, "user": {"profile": {"display_name": "Alice"}}}
    return client


def test_build_thread_context_excludes_double_hash_messages():
    """"##"-prefixed messages are never processed or responded to (see
    listeners/events/message.py / app_mentioned.py) — a private aside dropped into a
    thread must not leak into the model's context the first time a real message pulls
    this thread's history in."""
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "hello there"},
        {"ts": "2.0", "user": "U1", "text": "## just a private note, ignore this"},
        {"ts": "3.0", "user": "U1", "text": "  ##also private (leading whitespace)"},
        {"ts": "4.0", "user": "U1", "text": "actually useful message"},
    ])

    history = build_thread_context(client, "C1", "1.0", exclude_ts=None)

    assert history is not None
    texts = [m.parts[0].content for m in history if isinstance(m.parts[0], UserPromptPart)]
    assert not any("private note" in t or "also private" in t for t in texts)
    assert any("hello there" in t for t in texts)
    assert any("actually useful message" in t for t in texts)
    assert len(texts) == 2


def test_build_thread_context_returns_none_when_everything_is_double_hash():
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "## note one"},
        {"ts": "2.0", "user": "U1", "text": "## note two"},
    ])

    assert build_thread_context(client, "C1", "1.0", exclude_ts=None) is None


def test_build_thread_context_still_excludes_the_triggering_message():
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "earlier message"},
        {"ts": "2.0", "user": "U1", "text": "the message that triggered this turn"},
    ])

    history = build_thread_context(client, "C1", "1.0", exclude_ts="2.0")

    texts = [m.parts[0].content for m in history if isinstance(m.parts[0], UserPromptPart)]
    assert len(texts) == 1
    assert "earlier message" in texts[0]


def test_build_thread_context_does_not_attribute_other_bots_to_coolton(monkeypatch):
    """A different Slack app's messages must never become a ModelResponse — that
    role tells the model "you said this," and doing so for a third-party bot made
    coolton treat that bot's outputs as its own and mimic/continue them the first
    time it was mentioned in a thread it hadn't seen before."""
    monkeypatch.setenv("COOLTON_BOT_ID", "UCOOLTON")
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "hey can someone deploy this"},
        {
            "ts": "2.0",
            "user": "UOTHERBOT",
            "bot_id": "BOTHER",
            "username": "Deploybot",
            "text": "Deployment started for build #42",
        },
    ])

    history = build_thread_context(client, "C1", "1.0", exclude_ts=None)

    assert history is not None
    assert not any(isinstance(m, ModelResponse) for m in history)
    texts = [m.parts[0].content for m in history if isinstance(m.parts[0], UserPromptPart)]
    assert any("Deploybot" in t and "Deployment started" in t for t in texts)


def test_build_thread_context_attributes_coolton_own_messages_as_response(monkeypatch):
    monkeypatch.setenv("COOLTON_BOT_ID", "UCOOLTON")
    client = _client_with_messages([
        {
            "ts": "1.0",
            "user": "UCOOLTON",
            "bot_id": "BCOOLTON",
            "text": "sure, on it",
        },
    ])

    history = build_thread_context(client, "C1", "1.0", exclude_ts=None)

    assert history is not None
    assert len(history) == 1
    assert isinstance(history[0], ModelResponse)
    assert history[0].parts[0].content == "sure, on it"


# ---------------------------------------------------------------------------
# build_unseen_messages — a mention in a thread coolton already has context
# for picks up what was said since its last turn there.
# ---------------------------------------------------------------------------

from pydantic_ai.messages import ModelRequest  # noqa: E402

from thread_context.thread_history import build_unseen_messages  # noqa: E402


def _texts(model_messages):
    return [p.content for m in model_messages for p in m.parts]


def test_unseen_messages_keep_only_new_human_and_other_bot_messages(monkeypatch):
    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    monkeypatch.setenv("COOLTON_USER_ID", "UHELPER")
    history = [ModelRequest(parts=[UserPromptPart(content="U2 (Bob):\nsteered in already")])]
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "thread starter"},            # before the cutoff
        {"ts": "5.0", "user": "U1", "text": "what coolton already answered"},  # == cutoff
        {"ts": "6.0", "user": "UBOT", "bot_id": "B1", "text": "coolton's own reply"},
        {"ts": "6.5", "user": "UHELPER", "text": "posted by cooltonUser"},
        {"ts": "7.0", "user": "U2", "text": "steered in already"},
        {"ts": "8.0", "user": "U2", "text": "## private aside"},
        {"ts": "9.0", "user": "U3", "text": "new point from Carol"},
        {"ts": "9.5", "bot_id": "B9", "username": "otherbot", "text": "build failed"},
        {"ts": "10.0", "user": "U1", "text": "<@UBOT> what do you think?"},  # the mention being answered
    ])

    unseen = build_unseen_messages(client, "C1", "1.0", "5.0", exclude_ts="10.0", history=history)

    texts = _texts(unseen)
    assert "haven't seen them" in texts[0]  # header first
    assert texts[1:] == ["U3 (Alice):\nnew point from Carol", "[other bot] otherbot (B9):\nbuild failed"]
    assert client.conversations_replies.call_args.kwargs["oldest"] == "5.0"


def test_no_unseen_messages_returns_none():
    client = _client_with_messages([{"ts": "10.0", "user": "U1", "text": "<@UBOT> hi"}])
    assert build_unseen_messages(client, "C1", "1.0", "5.0", exclude_ts="10.0", history=[]) is None


def test_unseen_fetch_failure_returns_none():
    client = Mock()
    client.conversations_replies.return_value = {"ok": False, "error": "ratelimited"}
    assert build_unseen_messages(client, "C1", "1.0", "5.0", exclude_ts="10.0", history=[]) is None


def test_attachments_are_listed_with_their_file_ids():
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "here's the log", "files": [{"id": "F0AAA", "name": "build.log"}]},
        {"ts": "2.0", "user": "U2", "text": "", "files": [{"id": "F0BBB", "name": "screenshot.png"}, {"id": "F0CCC", "title": "notes"}]},
    ])
    history = build_thread_context(client, "C1", "1.0", exclude_ts="9.0")
    texts = [p.content for m in history for p in m.parts]
    assert texts[0].endswith("here's the log [attachments: build.log (F0AAA)]")
    # A file-only message is kept, not dropped for having no text.
    assert texts[1].endswith(" [attachments: screenshot.png (F0BBB), notes (F0CCC)]")


def test_unseen_catch_up_includes_file_only_messages():
    client = _client_with_messages([
        {"ts": "6.0", "user": "U3", "text": "", "files": [{"id": "F0DDD", "name": "diagram.png"}]},
        {"ts": "10.0", "user": "U1", "text": "<@UBOT> thoughts?"},
    ])
    unseen = build_unseen_messages(client, "C1", "1.0", "5.0", exclude_ts="10.0", history=[])
    assert unseen[1].parts[0].content.endswith("[attachments: diagram.png (F0DDD)]")


def test_another_bot_is_named_not_just_its_id(monkeypatch):
    from thread_context.thread_history import _to_model_message

    client = Mock()
    client.users_info.return_value = {"ok": True, "user": {"profile": {"display_name": "kyto"}}}
    profile = {"ts": "1.0", "user": "UB1", "bot_id": "B1", "bot_profile": {"name": "gorkie-dev"}, "text": "done"}
    by_user = {"ts": "2.0", "user": "UB2", "bot_id": "B2", "text": "working"}

    assert _texts([_to_model_message(client, profile, {}, "UBOT")]) == ["[other bot] gorkie-dev (UB1):\ndone"]
    assert _texts([_to_model_message(client, by_user, {}, "UBOT")]) == ["[other bot] kyto (UB2):\nworking"]



def test_btw_side_questions_stay_out_of_thread_context(monkeypatch):
    """A `!btw` was answered only to its asker (agent.btw): the next turn mustn't see it
    as a question nobody answered."""
    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    client = _client_with_messages([
        {"ts": "1.0", "user": "U1", "text": "thread starter"},
        {"ts": "6.0", "user": "U2", "text": "!btw what's that error?"},
        {"ts": "7.0", "user": "U2", "text": "<@UBOT> !btw which file?"},
        {"ts": "8.0", "user": "U3", "text": "new point from Carol, btw"},
    ])

    first = build_thread_context(client, "C1", "1.0", exclude_ts=None)
    unseen = build_unseen_messages(client, "C1", "1.0", "5.0", exclude_ts=None, history=[])

    assert [m.parts[0].content for m in first] == ["U1 (Alice):\nthread starter",
                                                   "U3 (Alice):\nnew point from Carol, btw"]
    assert _texts(unseen)[1:] == ["U3 (Alice):\nnew point from Carol, btw"]
