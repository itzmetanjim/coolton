"""agent.polls and its buttons: polls whose tallies update live."""

from unittest.mock import Mock

import pytest

from agent import polls
from listeners.actions.poll_actions import handle_poll_close, handle_poll_vote


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "UBANNED")
    monkeypatch.setattr("agent.admin_alerts.ADMIN_USER_IDS", ("UADMIN",))


def posted_poll(**kwargs):
    client = Mock()
    client.chat_postMessage.return_value = {"ts": "5.5"}
    result = polls.create(client, "C1", "1.1", "UMAKER", "Lunch?", ["Pizza", "Tacos", "Salad"], **kwargs)
    return client, result.split("`")[1]


def click(client, poll_id, option, user, message_ts="5.5"):
    body = {"user": {"id": user}, "channel": {"id": "C1"}, "message": {"thread_ts": "1.1", "ts": message_ts},
            "actions": [{"value": f"{poll_id}:{option}"}]}
    handle_poll_vote(Mock(), body, client)


def section_texts(client):
    blocks = client.chat_update.call_args.kwargs["blocks"]
    return [b["text"]["text"] for b in blocks if b["type"] == "section"]


def test_a_poll_is_posted_with_a_vote_button_per_option():
    client, poll_id = posted_poll()
    blocks = client.chat_postMessage.call_args.kwargs["blocks"]
    buttons = [b["accessory"]["action_id"] for b in blocks if "accessory" in b]
    assert buttons == ["poll_vote_0", "poll_vote_1", "poll_vote_2"]
    assert client.chat_postMessage.call_args.kwargs["thread_ts"] == "1.1"


def test_votes_move_and_can_be_taken_back_and_the_message_updates():
    client, poll_id = posted_poll()
    click(client, poll_id, 0, "U1")
    click(client, poll_id, 1, "U2")
    click(client, poll_id, 1, "U1")  # one choice: U1's vote moves to Tacos
    texts = section_texts(client)
    assert "0 votes" in texts[1] and "2 votes (100%)" in texts[2] and "<@U1>" in texts[2]
    click(client, poll_id, 1, "U2")  # clicking your own vote takes it back
    assert "1 vote (100%)" in section_texts(client)[2]
    assert "Tacos: 1" in polls.results_text(poll_id)
    click(client, poll_id, 0, "U3", message_ts="9.9")  # a copy of the button posted elsewhere
    assert "Pizza: 0" in polls.results_text(poll_id)


def test_multiple_choice_and_anonymous():
    client, poll_id = posted_poll(multiple=True, anonymous=True)
    click(client, poll_id, 0, "U1")
    click(client, poll_id, 2, "U1")
    texts = section_texts(client)
    assert "1 vote" in texts[1] and "1 vote" in texts[3]
    assert "<@U1>" not in " ".join(texts)
    assert "<@U1>" not in polls.results_text(poll_id)


def test_only_the_maker_closes_it_and_then_nobody_can_vote():
    client, poll_id = posted_poll()
    body = {"user": {"id": "U2"}, "channel": {"id": "C1"}, "message": {}, "actions": [{"value": poll_id}]}
    handle_poll_close(Mock(), body, client)
    assert "only whoever made" in client.chat_postEphemeral.call_args.kwargs["text"]
    body["user"]["id"] = "UMAKER"
    handle_poll_close(Mock(), body, client)
    blocks = client.chat_update.call_args.kwargs["blocks"]
    assert not any("accessory" in b for b in blocks)  # no more Vote buttons
    click(client, poll_id, 0, "U3")
    assert "closed" in client.chat_postEphemeral.call_args.kwargs["text"]


def test_banned_people_cant_vote_and_bad_polls_are_refused():
    client, poll_id = posted_poll()
    click(client, poll_id, 0, "UBANNED")
    client.chat_update.assert_not_called()
    assert polls.create(Mock(), "C1", "", "U1", "Q?", ["only one"]).startswith("Error")
    assert polls.create(Mock(), "C1", "", "U1", "Q?", ["same", "Same"]).startswith("Error")
    assert polls.create(Mock(), "C1", "", "U1", "", ["a", "b"]).startswith("Error")


def test_group_pings_in_a_poll_are_defused():
    client = Mock()
    client.chat_postMessage.return_value = {"ts": "5.5"}
    polls.create(client, "C1", "", "U1", "<!channel> lunch?", ["<!here> yes", "no"])
    text = str(client.chat_postMessage.call_args.kwargs["blocks"])
    assert "<!channel>" not in text and "<!here>" not in text
