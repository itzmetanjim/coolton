from types import SimpleNamespace
from unittest.mock import Mock

from agent.platform import PlatformAdapter
from agent.platforms.slack import SlackPlatform


def test_slack_adapter_preserves_user_message_shape():
    deps = SimpleNamespace(user_id="U123", channel_id="C123", thread_ts="1.2", message_ts="1.3")
    platform = SlackPlatform()
    assert isinstance(platform, PlatformAdapter)
    assert platform.format_user_message("hello", deps) == "U123 (U123):\nhello"


def test_slack_adapter_context_contains_legacy_fields():
    deps = SimpleNamespace(user_id="U123", channel_id="C123", thread_ts="1.2", message_ts="1.3", user_token=None)
    context = SlackPlatform().build_context_prompt(deps)
    assert "channel_id: `C123`" in context
    assert "thread_ts: `1.2`" in context
    assert "Your user_id (the HUMAN who messaged you): `U123`" in context


def test_slack_context_says_whether_the_conversation_is_private():
    """Seen live: coolton told someone a code channel was public "because this channel is
    public" when the channel she was in was private."""
    client = Mock()
    client.conversations_info.return_value = {"channel": {"name": "lilytest", "is_private": True}}
    deps = SimpleNamespace(user_id="U123", channel_id="CPRIVATE", thread_ts="1.2", message_ts="1.3", user_token=None)

    assert "This conversation is a private channel (#lilytest)" in SlackPlatform(client).build_context_prompt(deps)


def test_slack_context_says_which_mentioned_channels_can_be_read():
    """Seen live: asked to analyze a bare <#C0188CY57PZ>, coolton said it was private
    without trying to read it. It was #meta, a public channel."""
    from slack_sdk.errors import SlackApiError

    channels = {"CPUBLIC01": {"name": "meta"}, "CSECRET01": {"name": "secret-plans", "is_private": True}}

    def info(channel):
        if channel not in channels:
            raise SlackApiError("not found", {"ok": False, "error": "channel_not_found"})
        return {"channel": channels[channel]}

    client = Mock()
    client.conversations_info.side_effect = info
    deps = SimpleNamespace(user_id="U123", channel_id="CHERE0001", thread_ts="1.2", message_ts="1.3", user_token=None,
                           request_text="compare <#CPUBLIC01> and <#CSECRET01|> with <#CGONE0001|gone> and <#CHERE0001>")
    channels["CHERE0001"] = {"name": "here"}

    context = SlackPlatform(client).build_context_prompt(deps)
    assert ("Channels mentioned in the message: <#CPUBLIC01> is a public channel (#meta), so you can read it; "
            "<#CSECRET01> is private, so you can't read it; "
            "<#CGONE0001> is private (or doesn't exist), so you can't read it\n") in context
    assert "secret-plans" not in context


def test_build_turn_context_contains_volatile_fields():
    deps = SimpleNamespace(user_id="U123", channel_id="C123", thread_ts="1.2", message_ts="1.3")
    context = SlackPlatform().build_turn_context(deps, "anthropic:claude-sonnet-4-6", True)
    assert "1.3" in context
    assert "anthropic:claude-sonnet-4-6" in context
    assert "VISION-capable" in context


def test_build_turn_context_reflects_non_vision():
    deps = SimpleNamespace(user_id="U123", channel_id="C123", thread_ts="1.2", message_ts="1.3")
    context = SlackPlatform().build_turn_context(deps, "some-model", False)
    assert "NOT vision-capable" in context


def test_toolsets_includes_users_registered_mcp_servers(monkeypatch):
    deps = SimpleNamespace(user_id="U123", user_token="xoxp-test")
    monkeypatch.setattr(
        "agent.mcp_server_store.get_user_servers",
        lambda user_id: [{"id": "mcp_abc", "name": "My Notion", "url": "https://mcp.example.com/mcp"}],
    )
    monkeypatch.setattr(
        "agent.mcp_server_store.get_server_decrypted",
        lambda user_id, server_id: {"id": "mcp_abc", "name": "My Notion", "url": "https://mcp.example.com/mcp", "token": "tok"},
    )
    monkeypatch.setattr("agent.platforms.slack.MCPToolset", lambda transport, **kwargs: SimpleNamespace(kwargs=kwargs))

    toolsets = SlackPlatform().toolsets(deps)

    # the official Slack MCP server, built-in Context7, then the user's registered server
    assert len(toolsets) == 3
    assert toolsets[2].wrapped.wrapped.kwargs["id"] == "user_mcp_mcp_abc"


def test_toolsets_skips_user_mcp_when_none_registered(monkeypatch):
    deps = SimpleNamespace(user_id="U123", user_token="xoxp-test")
    monkeypatch.setattr("agent.mcp_server_store.get_user_servers", lambda user_id: [])
    monkeypatch.setattr("agent.platforms.slack.MCPToolset", lambda transport, **kwargs: SimpleNamespace(kwargs=kwargs))

    toolsets = SlackPlatform().toolsets(deps)
    assert len(toolsets) == 2  # Slack MCP + built-in Context7


def test_toolsets_one_broken_user_server_does_not_break_others(monkeypatch):
    deps = SimpleNamespace(user_id="U123", user_token="xoxp-test")
    monkeypatch.setattr(
        "agent.mcp_server_store.get_user_servers",
        lambda user_id: [
            {"id": "mcp_bad", "name": "Bad", "url": "https://bad.example.com/mcp"},
            {"id": "mcp_good", "name": "Good", "url": "https://good.example.com/mcp"},
        ],
    )
    monkeypatch.setattr(
        "agent.mcp_server_store.get_server_decrypted",
        lambda user_id, server_id: {"id": server_id, "name": server_id, "url": "https://x/mcp", "token": None},
    )

    def fake_mcp_toolset(transport, **kwargs):
        if kwargs.get("id") == "user_mcp_mcp_bad":
            raise RuntimeError("boom")
        return SimpleNamespace(kwargs=kwargs)

    monkeypatch.setattr("agent.platforms.slack.MCPToolset", fake_mcp_toolset)

    toolsets = SlackPlatform().toolsets(deps)
    # official Slack MCP toolset + Context7 + the one good user server, bad one dropped
    assert len(toolsets) == 3
    assert toolsets[2].wrapped.wrapped.kwargs["id"] == "user_mcp_mcp_good"


def test_toolsets_no_user_id_skips_user_mcp_lookup(monkeypatch):
    deps = SimpleNamespace(user_id=None, user_token="xoxp-test")
    lookup_mock = Mock()
    monkeypatch.setattr("agent.mcp_server_store.get_user_servers", lookup_mock)
    monkeypatch.setattr("agent.platforms.slack.MCPToolset", lambda transport, **kwargs: SimpleNamespace(kwargs=kwargs))

    SlackPlatform().toolsets(deps)
    lookup_mock.assert_not_called()
