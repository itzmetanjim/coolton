"""Regression tests for paths that skipped RFC 2i tags or coolton's file guard: posting
tools, channel names instead of ids, Slack MCP list comments, the web app's shared
pseudo-channel, failed tag lookups, the code channels app, event order on a mention that
added coolton, and the OAuth membership sync."""

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from agent import rfc_tags

MEMBERS_TOPIC = {"topic": {"value": "!--no-agents-as-members--!"}, "purpose": {"value": ""}}


@pytest.fixture
def quiet():
    """#quiet (C0QUIET001), a public channel tagged no-agents-as-members."""
    rfc_tags.TEST_CHANNELS["C0QUIET001"] = {"name": "quiet", **MEMBERS_TOPIC}
    return "C0QUIET001"


@pytest.fixture
def bot_posts(monkeypatch):
    posted = []
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.tools.slack_info.requests.post",
                        lambda url, **kw: posted.append(kw.get("json")) or Mock(json=lambda: {"ok": True}))
    return posted


def _ctx():
    ctx = MagicMock()
    ctx.deps.user_id = "U0USER0001"
    ctx.deps.on_behalf_of = ""
    ctx.deps.channel_id = "C0OTHER001"
    ctx.deps.client.chat_postMessage.return_value = {"ok": True, "ts": "1.0"}
    return ctx


# --- F07: post_message_tool and chat_postMessage ------------------------------------

def test_post_message_tool_refuses_a_members_tagged_channel(quiet, bot_posts):
    from agent.agent import post_message_tool

    out = post_message_tool(_ctx(), quiet, "hello")
    assert not bot_posts
    assert out.startswith("Error") and "no-agents-as-members" in out


def test_post_message_tool_still_posts_to_an_untagged_channel_and_a_dm(bot_posts):
    from agent.agent import post_message_tool

    assert "Message posted" in post_message_tool(_ctx(), "C0OPEN0001", "hello")
    assert "Message posted" in post_message_tool(_ctx(), "U0B2VTYER33", "hello")
    assert [p["channel"] for p in bot_posts] == ["C0OPEN0001", "U0B2VTYER33"]


def test_chat_postMessage_refuses_a_members_tagged_channel(quiet):
    from agent.agent import chat_postMessage

    ctx = _ctx()
    out = chat_postMessage(ctx, quiet, "hello")
    assert not ctx.deps.client.chat_postMessage.called
    assert "no-agents-as-members" in out


def test_chat_postMessage_still_dms_a_user(quiet):
    from agent.agent import chat_postMessage

    ctx = _ctx()
    assert chat_postMessage(ctx, "U0B2VTYER33", "hello") == "Message sent."
    assert ctx.deps.client.chat_postMessage.call_args.kwargs["channel"] == "U0B2VTYER33"


# --- F45: a channel name instead of an id ---------------------------------------------

def _public_channels(monkeypatch, channels):
    """conversations.list (agent.tools.slack_info._resolve_channel_id) returning `channels`."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr("agent.tools.slack_info.requests.get", lambda url, **kw: Mock(
        json=lambda: {"ok": True, "channels": channels, "response_metadata": {"next_cursor": ""}}))


def test_posting_by_name_into_a_members_tagged_channel_is_refused(quiet, monkeypatch):
    from agent.slack_access import check_api_call

    _public_channels(monkeypatch, [{"id": quiet, "name": "quiet"}])
    rfc_tags.TEST_CHANNELS["#quiet"] = LookupError("channel_not_found")  # conversations.info wants an id
    for name in ("#quiet", "quiet", f"<#{quiet}|quiet>"):
        denied = check_api_call("chat.postMessage", {"channel": name, "text": "hi"}, "C0CUR00001")
        assert denied and "no-agents-as-members" in denied, name


def test_posting_by_a_name_in_capitals_into_a_members_tagged_channel_is_refused(quiet, monkeypatch):
    from agent.slack_access import check_api_call

    _public_channels(monkeypatch, [{"id": quiet, "name": "quiet"}])
    rfc_tags.TEST_CHANNELS["QUIET"] = LookupError("channel_not_found")  # looks like an id, isn't one
    denied = check_api_call("chat.postMessage", {"channel": "QUIET", "text": "hi"}, "C0CUR00001")
    assert denied and "no-agents-as-members" in denied


def test_posting_by_a_name_that_doesnt_resolve_is_refused(monkeypatch):
    from agent.slack_access import check_api_call

    _public_channels(monkeypatch, [])
    denied = check_api_call("chat.postMessage", {"channel": "#secret-private", "text": "hi"}, "C0CUR00001")
    assert denied and "pass its id" in denied


def test_posting_by_name_into_an_untagged_public_channel_is_allowed(monkeypatch):
    from agent.slack_access import check_api_call

    _public_channels(monkeypatch, [{"id": "C0GENERAL1", "name": "general"}])
    assert check_api_call("chat.postMessage", {"channel": "#general", "text": "hi"}, "C0CUR00001") is None


def test_mcp_tool_naming_a_channel_by_name_is_checked_too(quiet, monkeypatch):
    from agent import slack_mcp_guard

    _public_channels(monkeypatch, [{"id": quiet, "name": "quiet"}])
    deps = SimpleNamespace(channel_id="C0CUR00001", thread_ts="1.0", user_id="U0USER0001", on_behalf_of="")
    _, err = slack_mcp_guard.guard_args("slack_schedule_message",
                                        {"channel_id": "#quiet", "message": "hi", "post_at": 1}, deps)
    assert err and "no-agents-as-members" in err


# --- F08: Slack MCP list comments -------------------------------------------------------

def test_list_comment_tools_go_through_the_file_guard(monkeypatch):
    import agent.slack_access as slack_access
    from agent import slack_mcp_guard

    monkeypatch.setattr(slack_access, "file_read_error", lambda *a, **k: "that list is in a private channel")
    monkeypatch.setattr(slack_access, "file_edit_error", lambda *a, **k: "not shared here")
    deps = SimpleNamespace(channel_id="C0PUBLIC01", thread_ts="1.0", user_id="U0USER0001", on_behalf_of="")
    for name, args in [
        ("slack_read_list_comments", {"list_id": "F0PRIV0001", "record_id": "Rec1"}),
        ("slack_add_list_comment", {"list_id": "F0PRIV0001", "record_id": "Rec1", "comment_text": "x"}),
        ("slack_update_list_comment", {"list_id": "F0PRIV0001", "record_id": "Rec1", "comment_ts": "1.1",
                                       "comment_text": "x"}),
    ]:
        out, err = slack_mcp_guard.guard_args(name, args, deps)
        assert out is None and err and "refused" in err, name


def test_commenting_on_a_list_shared_here_is_credited(monkeypatch):
    import agent.slack_access as slack_access
    from agent import slack_mcp_guard

    monkeypatch.setattr(slack_access, "file_read_error", lambda *a, **k: None)
    monkeypatch.setattr(slack_access, "file_edit_error", lambda *a, **k: None)
    deps = SimpleNamespace(channel_id="C0PUBLIC01", thread_ts="1.0", user_id="U0USER0001", on_behalf_of="")
    out, err = slack_mcp_guard.guard_args(
        "slack_add_list_comment", {"list_id": "F0LIST0001", "record_id": "Rec1", "comment_text": "done"}, deps)
    assert err is None
    assert out["comment_text"].startswith("done") and "<@U0USER0001>" in out["comment_text"]


# --- F16: the web app's shared "web" pseudo-channel -------------------------------------

def test_a_web_users_canvas_isnt_open_to_another_web_user(monkeypatch):
    from agent import created_slack_files, slack_access, slack_mcp_guard

    created_slack_files.remember("F0AAAAAAA", "web", "U0WEBUSRA")
    monkeypatch.setattr(slack_access, "file_read_error", lambda *a: "that file isn't shared with you")
    monkeypatch.setattr(slack_access, "file_edit_error", lambda *a: "that canvas isn't shared in this conversation")
    other = SimpleNamespace(channel_id="web", user_id="U0WEBUSRB", thread_ts="conv-b", on_behalf_of="")
    for name, args in [("slack_read_canvas", {"canvas_id": "F0AAAAAAA"}),
                       ("slack_update_canvas", {"canvas_id": "F0AAAAAAA", "content": "x"})]:
        _, err = slack_mcp_guard.guard_args(name, args, other)
        assert err, name
    # The person it was made for keeps using it, and a Slack channel still matches on its id.
    owner = SimpleNamespace(channel_id="web", user_id="U0WEBUSRA", thread_ts="conv-a", on_behalf_of="")
    assert slack_mcp_guard.guard_args("slack_read_canvas", {"canvas_id": "F0AAAAAAA"}, owner)[1] is None
    created_slack_files.remember("F0BBBBBBB", "C0CHAN0001", "U0SOMEONE")
    assert created_slack_files.created_for("F0BBBBBBB", "C0CHAN0001", "U0ANYONE1")


# --- F25: a failed tag lookup ---------------------------------------------------------------

def _failing_lookup(monkeypatch):
    def failing(channel_id):
        raise LookupError("ratelimited")

    monkeypatch.setattr(rfc_tags, "_info", failing)


def test_a_failed_refresh_keeps_the_known_tags(monkeypatch):
    rfc_tags.TEST_CHANNELS["C9"] = {"topic": {"value": "!--no-agents--!"}}
    assert rfc_tags.read_error("C9", "C1", "", "1.0")
    _failing_lookup(monkeypatch)
    assert rfc_tags.join_error("C9")  # refresh=True, rate-limited
    assert rfc_tags.read_error("C9", "C1", "", "1.0"), "no-agent-reads channel became readable"
    assert rfc_tags.member_error("C9")
    assert rfc_tags.subscription_error("C9")


def test_an_expired_entry_whose_lookup_fails_keeps_its_tags(monkeypatch):
    rfc_tags.TEST_CHANNELS["C9"] = {"topic": {"value": "!--no-agent-reads--!"}}
    assert rfc_tags.read_error("C9", "C1", "", "1.0")
    when, tags = rfc_tags._cache["C9"]
    rfc_tags._cache["C9"] = (when - rfc_tags.CACHE_SECONDS - 1, tags)
    _failing_lookup(monkeypatch)
    assert rfc_tags.read_error("C9", "C1", "", "1.0")


def test_rfc_report_says_when_it_shows_last_known_tags(monkeypatch):
    rfc_tags.TEST_CHANNELS["C9"] = {"topic": {"value": "!--no-agent-reads--!"}}
    assert "couldn't re-read" not in rfc_tags.report("C9")
    _failing_lookup(monkeypatch)
    out = rfc_tags.report("C9")
    assert "no-agent-reads" in out and "ratelimited" in out and "last known" in out


def test_last_known_tags_dont_let_coolton_join_without_a_fresh_read(monkeypatch):
    assert rfc_tags.join_error("C8") is None  # untagged, read fine
    _failing_lookup(monkeypatch)
    assert "won't join" in rfc_tags.join_error("C8")


# --- F29: the code channels app ------------------------------------------------------------

def test_code_channels_mention_in_a_tagged_channel_doesnt_invite_coolton(monkeypatch):
    import listeners.code_channel_app as cca
    import listeners.events.app_mentioned as am

    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    monkeypatch.setenv("COOLTON_USER_ID", "UCU")
    rfc_tags.TEST_CHANNELS["CTEAM"] = MEMBERS_TOPIC
    left = []
    monkeypatch.setattr(rfc_tags, "leave", lambda channel_id, mention=None: left.append(channel_id))
    registered, handled = [], []
    monkeypatch.setattr(cca, "_register_if_code_channel", lambda *a, **k: registered.append(a))
    monkeypatch.setattr(am, "handle_app_mentioned", lambda **k: handled.append(k))
    app_client, coolton = MagicMock(), MagicMock()
    cca.handle_code_channel_app_mention(
        {"channel": "CTEAM", "user": "U1", "ts": "1.0", "text": "<@UCODE> hi"}, app_client, coolton)
    assert not app_client.conversations_invite.called
    assert not registered and not handled
    assert left == ["CTEAM"]


def test_code_channels_command_in_a_tagged_channel_posts_nothing(monkeypatch):
    import listeners.code_channel_app as cca

    rfc_tags.TEST_CHANNELS["CTEAM"] = MEMBERS_TOPIC
    app_client, coolton = MagicMock(), MagicMock()
    cca.handle_command({"command": "/review", "text": "", "channel_id": "CTEAM", "user_id": "U1"},
                       app_client, coolton)
    assert not coolton.chat_postMessage.called
    assert not app_client.conversations_invite.called


# --- F58: the mention's event handled before member_joined_channel -------------------------

def test_a_mention_handled_before_the_join_event_still_gets_the_line(monkeypatch):
    posts = []
    monkeypatch.setattr(rfc_tags.requests, "post",
                        lambda url, **kw: posts.append((url.rsplit("/", 1)[1], kw.get("json") or {}))
                        or Mock(json=lambda: {"ok": True}))
    from agent import stop_store

    monkeypatch.setattr(stop_store, "_stop_times", {})
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp")
    monkeypatch.setattr(rfc_tags, "JOIN_GRACE_SECONDS", 3600)
    monkeypatch.setattr(rfc_tags, "MENTION_JOIN_WAIT_SECONDS", 3.0)
    monkeypatch.setattr(rfc_tags.threading, "Timer", Mock())
    rfc_tags.TEST_CHANNELS["C1"] = MEMBERS_TOPIC

    # Bolt runs the two events on separate threads; the app_mention one gets there first.
    join = threading.Thread(target=lambda: (time.sleep(0.2), rfc_tags.added("C1")))
    join.start()
    assert rfc_tags.enforce("C1", mention={"ts": "5.5", "channel": "C1"})
    join.join()
    lines = [body for method, body in posts if method == "chat.postMessage"]
    assert len(lines) == 1 and lines[0]["thread_ts"] == "5.5"


# --- F67: the OAuth membership sync ----------------------------------------------------------

def test_membership_sync_doesnt_reinvite_the_bot_into_a_tagged_channel(monkeypatch):
    import slack_sdk

    import oauth_sync

    client = MagicMock()
    client.users_conversations.return_value = {
        "ok": True,
        "channels": [{"id": "C0TAGGED", "name": "quiet", **MEMBERS_TOPIC},
                     {"id": "C0OPEN01", "name": "open", "topic": {"value": ""}, "purpose": {"value": ""}}],
        "response_metadata": {"next_cursor": ""},
    }
    monkeypatch.setattr(slack_sdk, "WebClient", lambda token=None: client)
    monkeypatch.setenv("SLACK_TEAM_ID", "T1")
    summary = oauth_sync.sync_bot_membership("xoxp-test", "UBOT")
    assert [c.kwargs["channel"] for c in client.conversations_invite.call_args_list] == ["C0OPEN01"]
    assert any(s.startswith("C0TAGGED") for s in summary["skipped"])
