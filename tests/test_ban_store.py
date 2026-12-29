import json

import pytest

from agent import ban_store as store


@pytest.fixture
def tmp_store(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "BAN_STORE_FILE", str(tmp_path / "ban_store.json"))
    return tmp_path


def test_unban_then_not_banned(tmp_store):
    store.ban_user("U1")
    store.unban_user("U1")
    assert store.is_banned("U1") is False


def test_users_are_independent(tmp_store):
    store.ban_user("U1")
    assert store.is_banned("U1") is True
    assert store.is_banned("U2") is False


def test_corrupt_file_falls_back_to_unbanned(tmp_store):
    (tmp_store / "ban_store.json").write_text("{nope")
    assert store.is_banned("U1") is False


def test_non_dict_top_level_json_falls_back_to_unbanned(tmp_store):
    """A hand-edited or otherwise corrupted file whose top level parses as
    valid JSON but isn't an object (e.g. a bare list) must not raise
    AttributeError the next time something calls .get() on it."""
    (tmp_store / "ban_store.json").write_text("[]")
    assert store.is_banned("U1") is False


def test_non_dict_entry_for_a_user_falls_back_to_unbanned(tmp_store):
    (tmp_store / "ban_store.json").write_text('{"U1": true}')
    assert store.is_banned("U1") is False


def test_persists_to_disk(tmp_store):
    store.ban_user("U1", reason="spamming")
    data = json.loads((tmp_store / "ban_store.json").read_text())
    assert data["U1"]["banned"] is True
    assert data["U1"]["reason"] == "spamming"


def test_format_announcement_ban_with_reason():
    text = store.format_announcement("ban", "U123", "being annoying")
    assert text == (
        "*A user has been banned from Coolton.*\n\n"
        "*User:* <@U123>\n"
        "*Reason:* being annoying\n"
        "*Duration:* permanent"
    )


def test_format_announcement_ban_without_reason_omits_reason_line():
    text = store.format_announcement("ban", "U123", "")
    assert text == "*A user has been banned from Coolton.*\n\n*User:* <@U123>\n*Duration:* permanent"
    assert "Reason" not in text


def test_format_announcement_unban():
    text = store.format_announcement("unban", "U123", "")
    assert text.startswith("*A user has been unbanned from Coolton.*")


def test_apply_ban_command_bans_and_announces(tmp_store):
    from unittest.mock import Mock

    client = Mock()
    store.apply_ban_command(client, "ban", "U123", "being annoying")
    assert store.is_banned("U123") is True
    client.chat_postMessage.assert_called_once()
    kwargs = client.chat_postMessage.call_args.kwargs
    assert kwargs["channel"] == store.ANNOUNCE_CHANNEL_ID
    assert "banned" in kwargs["text"]
    assert "U123" in kwargs["text"]


def test_apply_ban_command_unbans_and_announces(tmp_store):
    from unittest.mock import Mock

    store.ban_user("U123")
    client = Mock()
    store.apply_ban_command(client, "unban", "U123", "")
    assert store.is_banned("U123") is False
    kwargs = client.chat_postMessage.call_args.kwargs
    assert "unbanned" in kwargs["text"]


@pytest.mark.parametrize("reason,expected", [
    ("spamming !duration 7d", ("spamming", 7 * 86400, "7 days")),
    ("spamming [!duration 12h]", ("spamming", 12 * 3600, "12 hours")),
    ("!duration 1w", ("", 604800, "1 week")),
    ("spamming", ("spamming", None, "")),
    ("spamming !duration forever", ("spamming !duration forever", None, "")),
])
def test_a_ban_reason_can_end_with_its_duration(reason, expected):
    assert store.split_duration(reason) == expected


def test_a_timed_ban_ends_by_itself(tmp_store, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    sent = []
    client = type("C", (), {"chat_postMessage": lambda self, **kw: sent.append(kw)})()

    store.apply_ban_command(client, "ban", "U1", "spamming [!duration 2d]")

    assert store.is_banned("U1")
    entry = json.loads((tmp_store / "ban_store.json").read_text())["U1"]
    assert entry["reason"] == "spamming" and entry["until"] == 1_000_000 + 2 * 86400
    assert "*Duration:* 2 days, until <!date^1172800^" in sent[0]["text"]
    now[0] += 2 * 86400 + 1
    assert not store.is_banned("U1")


def test_a_ban_without_a_duration_is_permanent(tmp_store):
    sent = []
    client = type("C", (), {"chat_postMessage": lambda self, **kw: sent.append(kw)})()
    store.apply_ban_command(client, "ban", "U1", "spamming")
    assert store.is_banned("U1")
    assert "*Duration:* permanent" in sent[0]["text"]



def test_a_zero_length_ban_is_over_at_once_not_permanent(tmp_store):
    from unittest.mock import MagicMock

    store.apply_ban_command(MagicMock(), "ban", "U1", "oops [!duration 0s]")

    assert store.is_banned("U1") is False
