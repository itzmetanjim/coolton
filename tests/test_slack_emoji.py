"""agent.tools.slack_emoji.fetch_emoji: an existing emoji's own image, for editing."""


def _fetch_setup(monkeypatch, emoji):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent.tools import slack_emoji

    slack_emoji._list_cache.update(at=0.0, emoji={})
    client = Mock()
    client.emoji_list.return_value = {"emoji": emoji}
    written = {}
    sandbox = SimpleNamespace(files=SimpleNamespace(write=lambda path, data: written.__setitem__(path, data)))
    monkeypatch.setattr("agent.sandbox_helpers.get_or_create_sandbox", lambda c, t: (sandbox, {}))
    monkeypatch.setattr(slack_emoji.requests, "get",
                        lambda url, timeout: SimpleNamespace(content=b"GIF89a...", raise_for_status=lambda: None))
    return slack_emoji, client, written


def test_an_alias_is_followed_to_the_real_image(monkeypatch):
    slack_emoji, client, written = _fetch_setup(monkeypatch, {
        "parrot": "alias:party-parrot", "party-parrot": "https://emoji.slack-edge.com/T1/party-parrot/abc.gif"})
    result = slack_emoji.fetch_emoji(client, "C1", "1.1", ":parrot:")
    assert written == {"/home/user/emoji/party-parrot.gif": b"GIF89a..."}
    assert "animated GIF" in result and ":parrot: is an alias of :party-parrot:" in result


def test_a_standard_or_unknown_emoji_says_where_to_get_one(monkeypatch):
    slack_emoji, client, written = _fetch_setup(monkeypatch, {})
    result = slack_emoji.fetch_emoji(client, "C1", "1.1", "tada")
    assert result.startswith("Error") and "Twemoji" in result and written == {}


def test_the_emoji_list_is_cached(monkeypatch):
    slack_emoji, client, _ = _fetch_setup(monkeypatch, {"a": "https://emoji.slack-edge.com/T1/a/1.png"})
    slack_emoji.fetch_emoji(client, "C1", "1.1", "a")
    slack_emoji.fetch_emoji(client, "C1", "1.1", "a")
    client.emoji_list.assert_called_once()
