"""agent.triggers: run a prompt once a message gets N replies or reactions."""

from unittest.mock import Mock

import pytest

from agent import triggers

REAL_FIRE = triggers._fire  # the fixture replaces it; one test needs the real one
LINK = "https://hackclub.enterprise.slack.com/archives/C0WATCH/p1700000000123456"


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(triggers, "TRIGGERS_FILE", str(tmp_path / "triggers.json"))
    monkeypatch.setattr(triggers, "_watched", None)
    monkeypatch.setattr(triggers, "_watched_mtime", None)
    monkeypatch.setattr("agent.slack_access.channel_read_error", lambda *a, **k: None)
    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: False)
    fired = []
    monkeypatch.setattr(triggers, "_fire", lambda t: fired.append(t))
    return fired


def make(kind="reactions", count=3, emoji="+1", user="U1", link=LINK):
    return triggers.create(user, "C0HOME", "9.9", link, kind, count, "open the PR", emoji)


def test_links_must_be_real_slack_message_links():
    assert triggers.parse_link(LINK) == ("C0WATCH", "1700000000.123456")
    for bad in ("javascript:alert(1)//x.slack.com/archives/C0WATCH/p1700000000123456",
                "https://evil.example/archives/C0WATCH/p1700000000123456",
                "https://slack.com.evil.example/archives/C0WATCH/p1700000000123456", "not a link"):
        assert triggers.parse_link(bad) is None
    assert make(link="https://evil.example/archives/C0WATCH/p1700000000123456").startswith("Error")


def test_bad_settings_are_refused():
    assert make(kind="views").startswith("Error")
    assert make(count=0).startswith("Error")
    assert triggers.create("U1", "C0HOME", "9.9", LINK, "replies", 3, "  ").startswith("Error")


def test_a_reaction_trigger_fires_once_when_the_count_is_reached(store):
    assert make().startswith("Set trigger")
    client = Mock()
    client.reactions_get.return_value = {"message": {"reactions": [{"name": "+1", "count": 2}, {"name": "eyes", "count": 5}]}}
    event = {"reaction": "+1", "item": {"type": "message", "channel": "C0WATCH", "ts": "1700000000.123456"}}
    triggers.on_reaction(client, event)
    assert store == []  # 2 of 3 :+1: (the :eyes: don't count)
    client.reactions_get.return_value = {"message": {"reactions": [{"name": "+1::skin-tone-2", "count": 3}]}}
    triggers.on_reaction(client, event)
    triggers.on_reaction(client, event)
    assert len(store) == 1 and store[0]["prompt"] == "open the PR"
    assert triggers.user_triggers("U1") == []  # fired once, then gone


def test_other_emoji_and_unwatched_messages_cost_no_slack_call():
    make()
    client = Mock()
    triggers.on_reaction(client, {"reaction": "eyes", "item": {"type": "message", "channel": "C0WATCH", "ts": "1700000000.123456"}})
    triggers.on_reaction(client, {"reaction": "+1", "item": {"type": "message", "channel": "C0OTHER", "ts": "1.1"}})
    triggers.on_message(client, {"channel": "C0OTHER", "ts": "2.2", "thread_ts": "1.1"})
    client.reactions_get.assert_not_called()
    client.conversations_replies.assert_not_called()


def test_a_reply_trigger_counts_the_messages_replies(store):
    make(kind="replies", count=5, emoji="")
    client = Mock()
    client.conversations_replies.return_value = {"messages": [{"ts": "1700000000.123456", "reply_count": 4}]}
    reply = {"channel": "C0WATCH", "ts": "1700000099.000001", "thread_ts": "1700000000.123456"}
    triggers.on_message(client, reply)
    assert store == []
    client.conversations_replies.return_value = {"messages": [{"ts": "1700000000.123456", "reply_count": 5}]}
    triggers.on_message(client, reply)
    assert len(store) == 1


def test_people_cancel_only_their_own_and_have_a_limit():
    result = make()
    trigger_id = result.split("`")[1]
    assert triggers.cancel("U2", trigger_id).startswith("Error")
    assert triggers.cancel("U1", trigger_id).startswith("Cancelled")
    for _ in range(triggers.MAX_PER_USER):
        assert make().startswith("Set")
    assert make().startswith("Error")


def test_firing_runs_the_prompt_in_the_thread_it_was_set_up_in(monkeypatch):
    dispatched = []
    monkeypatch.setattr("agent.background_jobs_poller._dispatch_wake",
                        lambda c, t, user, banner, prompt, owner_id="": dispatched.append((c, t, user, owner_id, prompt)))
    trigger = {"id": "abc", "user_id": "U1", "kind": "reactions", "emoji": "+1", "count": 3, "prompt": "open the PR",
               "origin_channel": "C0HOME", "origin_thread": "9.9", "link": LINK}
    REAL_FIRE(trigger)
    import time
    for _ in range(50):
        if dispatched:
            break
        time.sleep(0.02)
    channel, thread, user, owner, prompt = dispatched[0]
    assert (channel, thread, user, owner) == ("C0HOME", "9.9", "AUTOMATED", "U1")
    assert "open the PR" in prompt and "3 :+1: reactions" in prompt


def test_a_trigger_written_by_another_process_is_seen(store, monkeypatch):
    client = Mock()
    triggers.on_reaction(client, {"reaction": "+1", "item": {"type": "message", "channel": "C0WATCH", "ts": "1700000000.123456"}})
    client.reactions_get.assert_not_called()  # nothing watched yet; the index is built
    from agent.json_file import save_json
    import os
    import time
    save_json(triggers.TRIGGERS_FILE, {"triggers": [{
        "id": "ext", "user_id": "U1", "channel_id": "C0WATCH", "message_ts": "1700000000.123456", "kind": "reactions",
        "emoji": "", "count": 1, "prompt": "p", "origin_channel": "C0HOME", "origin_thread": "9.9", "link": LINK,
        "created_at": time.time(), "expires_at": time.time() + 60}]})
    later = time.time() + 5
    os.utime(triggers.TRIGGERS_FILE, (later, later))  # a different mtime even on coarse filesystems
    client.reactions_get.return_value = {"message": {"reactions": [{"name": "eyes", "count": 1}]}}
    triggers.on_reaction(client, {"reaction": "eyes", "item": {"type": "message", "channel": "C0WATCH", "ts": "1700000000.123456"}})
    assert [t["id"] for t in store] == ["ext"]


def test_cooltons_own_reactions_dont_count(store, monkeypatch):
    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    monkeypatch.setenv("COOLTON_USER_ID", "UCU")
    make(count=2)
    client = Mock()
    client.reactions_get.return_value = {"message": {"reactions": [
        {"name": "+1", "count": 3, "users": ["UBOT", "UCU", "U5"]}]}}
    event = {"reaction": "+1", "item": {"type": "message", "channel": "C0WATCH", "ts": "1700000000.123456"}}
    triggers.on_reaction(client, event)
    assert store == []  # only U5's counts
    client.reactions_get.return_value = {"message": {"reactions": [
        {"name": "+1", "count": 4, "users": ["UBOT", "UCU", "U5", "U6"]}]}}
    triggers.on_reaction(client, event)
    assert len(store) == 1

