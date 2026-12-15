"""Edits to messages coolton is working on or just answered (listeners.events.edits,
listeners.actions.edit_actions)."""
import time
from unittest.mock import Mock, patch

import pytest

from agent import active_runs, answered_messages, inflight_runs, rfc_tags, signing, steering_store
from listeners.actions import edit_actions
from listeners.events import edits
from listeners.events.message import handle_message

CHANNEL, THREAD, MSG = "C1", "100.1", "200.1"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(inflight_runs, "STORE_PATH", tmp_path / "inflight_runs.json")
    monkeypatch.setenv("COOLTON_WEB_SECRET", "test-secret")
    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    monkeypatch.setenv("COOLTON_USER_ID", "UCOOLTONUSER")
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
    monkeypatch.setattr("agent.leave_thread_store.is_thread_engaged", lambda *a, **k: True)
    answered_messages.clear()
    steering_store._queued.clear()
    active_runs._active_since.clear()
    edit_actions._used.clear()
    yield
    answered_messages.clear()
    steering_store._queued.clear()
    active_runs._active_since.clear()


def _edit(ts=MSG, user="U1", old="helo wrld", new="hello world", thread_ts=THREAD, channel=CHANNEL,
          channel_type="channel", edited=True, **message_extra):
    message = {"type": "message", "user": user, "text": new, "ts": ts, **message_extra}
    if thread_ts:
        message["thread_ts"] = thread_ts
    if edited:
        message["edited"] = {"user": user, "ts": "300.1"}
    return {
        "type": "message", "subtype": "message_changed", "channel": channel, "channel_type": channel_type,
        "hidden": True, "message": message,
        "previous_message": {"type": "message", "user": user, "text": old, "ts": ts},
    }


def _handle(event, client=None):
    client = client or Mock()
    context = Mock(channel_id=event["channel"], user_id=None, user_token=None)
    edits.handle_edit(client, context, event, Mock())
    return client


def _running_turn(message_ts=THREAD, user_id="U1"):
    active_runs.mark_run_started(CHANNEL, THREAD, time.time())
    inflight_runs.record_start(CHANNEL, THREAD, message_ts=message_ts, user_id=user_id, text="hi", is_slack=True)


def _queued():
    return steering_store.peek_steering_messages(CHANNEL, THREAD)


# --- what isn't an edit ------------------------------------------------------------------

@pytest.mark.parametrize("sender", [
    {"bot_id": "B1", "user": "UBOT"},  # coolton's own streamed / chat_update'd reply
    {"user": "UCOOLTONUSER"},  # cooltonUser updating its own post, with no bot_id
    {"user": "U1", "subtype": "bot_message"},
])
def test_coolton_or_bot_updates_return_before_touching_slack(sender):
    _running_turn(message_ts=MSG)
    answered_messages.record(CHANNEL, MSG, THREAD, sender["user"])
    event = _edit(user=sender["user"], **{k: v for k, v in sender.items() if k != "user"})
    client = _handle(event)
    assert client.mock_calls == []
    assert _queued() == []


def test_an_unfurl_or_reply_count_update_with_unchanged_text_is_ignored():
    _running_turn(message_ts=MSG)
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    client = _handle(_edit(old="hello", new="hello", edited=False, attachments=[{"title": "a link"}]))
    assert client.mock_calls == []
    assert _queued() == []


# --- during a running turn ---------------------------------------------------------------

def test_editing_the_message_a_running_turn_answers_steers_it_with_old_and_new_text():
    """Through the real message handler, as Slack delivers it."""
    _running_turn(message_ts=MSG)
    client = Mock()
    context = Mock(channel_id=CHANNEL, user_id=None, user_token=None)
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        handle_message(client=client, context=context, event=_edit(), logger=Mock(), say=Mock(),
                       say_stream=Mock(), set_status=None)
    run_turn.assert_not_called()
    [queued] = _queued()
    assert queued["text"] == "(edited their message) was: helo wrld\nnow: hello world"
    assert (queued["user_id"], queued["message_ts"]) == ("U1", MSG)
    client.reactions_add.assert_called_once_with(channel=CHANNEL, timestamp=MSG, name="white_check_mark")


def test_a_long_old_text_is_cut_short_in_the_steer():
    _running_turn(message_ts=MSG)
    _handle(_edit(old="x" * 2000))
    text = _queued()[0]["text"]
    assert "x" * 500 + "…\nnow: hello world" in text and "x" * 501 not in text


def test_someone_elses_edit_to_their_own_side_message_does_not_steer():
    _running_turn(message_ts=THREAD, user_id="U1")
    client = _handle(_edit(user="U2"))
    assert _queued() == []
    client.reactions_add.assert_not_called()


def test_the_requesters_edit_to_another_of_their_messages_steers_only_in_a_followed_thread(monkeypatch):
    _running_turn(message_ts=THREAD, user_id="U1")
    _handle(_edit(user="U1"))
    assert [m["user_id"] for m in _queued()] == ["U1"]

    steering_store._queued.clear()
    monkeypatch.setattr("agent.leave_thread_store.is_thread_engaged", lambda *a, **k: False)
    _handle(_edit(user="U1"))
    assert _queued() == []


@pytest.mark.parametrize("old, new", [("## private aside", "hello"), ("hello", "## now an aside"),
                                      ("helo", "!stop"), ("helo", "!btw what did i miss?"),
                                      ("helo", "!pin use metric"), ("helo", "!fork #C123 try the other approach")])
def test_asides_and_commands_are_never_steered(old, new):
    _running_turn(message_ts=MSG)
    client = _handle(_edit(old=old, new=new))
    assert _queued() == []
    assert client.mock_calls == []


def test_a_banned_editor_gets_nothing(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda user_id: user_id == "U1")
    _running_turn(message_ts=MSG)
    _handle(_edit())
    assert _queued() == []


def test_a_no_agents_as_members_channel_does_nothing(monkeypatch):
    monkeypatch.setattr(rfc_tags.requests, "post", Mock(return_value=Mock(json=lambda: {"ok": True})))
    monkeypatch.setattr("agent.stop_store._stop_times", {})
    rfc_tags.TEST_CHANNELS[CHANNEL] = {"topic": {"value": "!--no-agents-as-members--!"}}
    _running_turn(message_ts=MSG)
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    client = _handle(_edit())
    assert _queued() == []
    client.chat_postEphemeral.assert_not_called()

    active_runs._active_since.clear()
    client = _handle(_edit(new="hello again"))
    client.chat_postEphemeral.assert_not_called()


# --- after coolton answered --------------------------------------------------------------

def _offered_token(client) -> str:
    kwargs = client.chat_postEphemeral.call_args.kwargs
    return kwargs["blocks"][1]["elements"][0]["value"]


def test_an_edit_to_a_message_answered_recently_offers_its_author_a_reanswer():
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    client = _handle(_edit())
    kwargs = client.chat_postEphemeral.call_args.kwargs
    assert (kwargs["channel"], kwargs["user"], kwargs["thread_ts"]) == (CHANNEL, "U1", THREAD)
    payload = signing.verify(edits.REANSWER_PURPOSE, _offered_token(client))
    assert {k: payload[k] for k in "ctmu"} == {"c": CHANNEL, "t": THREAD, "m": MSG, "u": "U1"}
    assert _queued() == []

    # A second quick edit doesn't stack another prompt.
    client = _handle(_edit(new="hello world!"))
    client.chat_postEphemeral.assert_not_called()


def test_no_offer_after_fifteen_minutes(monkeypatch):
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    later = time.time() + answered_messages.WINDOW_SECONDS + 1
    monkeypatch.setattr(answered_messages.time, "time", lambda: later)
    client = _handle(_edit())
    client.chat_postEphemeral.assert_not_called()


def test_no_offer_for_a_message_coolton_never_answered_or_without_a_signing_secret(monkeypatch):
    answered_messages.record(CHANNEL, "999.9", THREAD, "U1")  # a different message
    client = _handle(_edit())
    client.chat_postEphemeral.assert_not_called()

    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    monkeypatch.delenv("COOLTON_WEB_SECRET")
    client = _handle(_edit())
    client.chat_postEphemeral.assert_not_called()


# --- the Re-answer button ----------------------------------------------------------------

def _token(user="U1", at=None, purpose=edits.REANSWER_PURPOSE):
    return signing.sign(purpose, {"c": CHANNEL, "t": THREAD, "m": MSG, "u": user, "at": int(at or time.time())})


def _click(token, clicker="U1", current_text="hello world, edited twice"):
    client = Mock()
    client.conversations_replies.return_value = {"messages": [
        {"ts": THREAD, "user": "U9", "text": "the thread's first message"},
        {"ts": MSG, "user": "U1", "text": current_text},
    ]}
    respond = Mock()
    body = {"user": {"id": clicker}, "team": {"id": "T1"}, "actions": [{"action_id": "edit_reanswer", "value": token}]}
    with patch("listeners.events.turn.run_agent_turn") as run_turn, \
         patch("thread_context.conversation_store.get_history", return_value=["history"]):
        edit_actions.reanswer(body, client, respond)
    return run_turn, respond, client


def test_the_authors_click_answers_what_the_message_says_now():
    run_turn, respond, client = _click(_token())
    kwargs = run_turn.call_args.kwargs
    assert kwargs["text"] == edit_actions.REANSWER_NOTE + "hello world, edited twice"
    assert (kwargs["channel_id"], kwargs["thread_ts"], kwargs["message_ts"], kwargs["user_id"]) == (
        CHANNEL, THREAD, MSG, "U1")
    assert kwargs["history"] == ["history"]
    respond.assert_called_once_with(delete_original=True)


def test_the_click_steers_instead_if_coolton_is_already_working_there():
    active_runs.mark_run_started(CHANNEL, THREAD, time.time())
    run_turn, _, _ = _click(_token())
    run_turn.assert_not_called()
    assert _queued()[0]["text"].endswith("hello world, edited twice")


def test_a_click_by_anyone_but_the_author_is_refused():
    run_turn, respond, client = _click(_token(user="U1"), clicker="U2")
    run_turn.assert_not_called()
    client.conversations_replies.assert_not_called()


def test_a_forged_or_expired_button_is_refused():
    run_turn, _, client = _click(_token(purpose="something_else"))
    run_turn.assert_not_called()
    client.conversations_replies.assert_not_called()

    run_turn, respond, _ = _click(_token(at=time.time() - edit_actions.BUTTON_TTL_SECONDS - 5))
    run_turn.assert_not_called()
    assert "expired" in respond.call_args.kwargs["text"]


def test_a_message_that_became_an_aside_is_not_answered():
    run_turn, respond, _ = _click(_token(), current_text="## never mind")
    run_turn.assert_not_called()
    respond.assert_called_once()
    assert "delete_original" not in respond.call_args.kwargs


# --- more of what isn't taken ------------------------------------------------------------

def test_changed_text_without_an_edited_mark_is_not_an_edit():
    """Slack rewriting a message's text itself (no `edited` field) isn't the person editing."""
    _running_turn(message_ts=MSG)
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    client = _handle(_edit(edited=False))
    assert client.mock_calls == []
    assert _queued() == []


def test_an_admin_editing_someone_elses_message_is_not_their_edit():
    _running_turn(message_ts=MSG)
    event = _edit()
    event["message"]["edited"]["user"] = "UADMIN"
    client = _handle(event)
    assert client.mock_calls == []
    assert _queued() == []


@pytest.mark.parametrize("new", ["&lt;&gt; not for you, coolton", "<!here> anyone around?"])
def test_an_edit_into_what_coolton_never_answers_unmentioned_is_not_steered(new):
    _running_turn(message_ts=MSG)
    client = _handle(_edit(new=new))
    assert _queued() == []
    assert client.mock_calls == []


def test_an_edit_in_a_huddles_thread_is_left_to_the_huddle(monkeypatch):
    from agent import huddle
    monkeypatch.setitem(huddle._sessions, (CHANNEL, THREAD), object())
    _running_turn(message_ts=MSG)
    answered_messages.record(CHANNEL, MSG, THREAD, "U1")
    client = _handle(_edit())
    assert _queued() == []
    client.chat_postEphemeral.assert_not_called()


def test_the_requesters_side_edit_does_not_steer_under_no_agent_thread_subscriptions():
    rfc_tags.TEST_CHANNELS[CHANNEL] = {"topic": {"value": "!--no-agent-thread-subscriptions--!"}}
    _running_turn(message_ts=THREAD, user_id="U1")
    _handle(_edit(user="U1"))
    assert _queued() == []


def test_in_a_dm_the_requesters_side_edit_steers_without_any_thread_join(monkeypatch):
    monkeypatch.setattr("agent.leave_thread_store.is_thread_engaged", lambda *a, **k: False)
    active_runs.mark_run_started("D1", THREAD, time.time())
    inflight_runs.record_start("D1", THREAD, message_ts=THREAD, user_id="U1", text="hi", is_slack=True)
    _handle(_edit(channel="D1", channel_type="im"))
    assert [m["text"] for m in steering_store.peek_steering_messages("D1", THREAD)] == [
        "(edited their message) was: helo wrld\nnow: hello world"]


def test_the_offer_goes_to_the_conversation_coolton_answered_in():
    """A code channel's channel-level message (thread_ts "") someone later replied to in a
    thread: the offer and its button still point at the channel-level conversation."""
    answered_messages.record(CHANNEL, MSG, "", "U1")
    client = _handle(_edit(thread_ts=MSG))
    assert client.chat_postEphemeral.call_args.kwargs["thread_ts"] is None
    assert signing.verify(edits.REANSWER_PURPOSE, _offered_token(client))["t"] == ""


# --- more of the button ------------------------------------------------------------------

def test_a_double_click_answers_once():
    token = _token()
    run_turn, _, _ = _click(token)
    run_turn.assert_called_once()
    run_turn, _, client = _click(token)
    run_turn.assert_not_called()
    client.conversations_replies.assert_not_called()


@pytest.mark.parametrize("current", [{"text": "!stop"}, {"text": "hi", "app_id": "A1"},
                                     {"text": "hi", "subtype": "tombstone"}])
def test_a_message_that_is_now_a_command_an_app_post_or_gone_is_not_answered(current):
    client = Mock()
    client.conversations_replies.return_value = {"messages": [{"ts": MSG, "user": "U1", **current}]}
    body = {"user": {"id": "U1"}, "team": {"id": "T1"}, "actions": [{"value": _token()}]}
    with patch("listeners.events.turn.run_agent_turn") as run_turn:
        edit_actions.reanswer(body, client, Mock())
    run_turn.assert_not_called()
