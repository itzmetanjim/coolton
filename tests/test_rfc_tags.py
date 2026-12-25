"""RFC 2i Agent Rule Tags (agent.rfc_tags) and where coolton enforces them.

Channels come from conftest's `_no_real_rfc_tags`: untagged unless a test puts a channel
object (topic/purpose) in rfc_tags.TEST_CHANNELS.
"""

from unittest.mock import Mock, patch

import pytest

from agent import rfc_tags
from agent.rfc_tags import MEMBERS, READS, SUBSCRIPTIONS, ignored_text, parse

from tests.test_event_handlers import _mention, _msg, ctx  # noqa: F401  (ctx is a fixture)


def tagged(channel_id, topic="", purpose="", **extra):
    rfc_tags.TEST_CHANNELS[channel_id] = {"topic": {"value": topic}, "purpose": {"value": purpose}, **extra}


def unicode_tag(text):
    """`text` written in Unicode tag characters (ASCII + 0xE0000)."""
    return "".join(chr(0xE0000 + ord(c)) for c in text)


# --- parsing ------------------------------------------------------------------------

def test_a_tag_is_found_anywhere_in_the_topic_or_the_description():
    found, ignored = parse("welcome! !--no-agent-reads--! be nice", "topic")
    assert [(f.tag, f.field, f.form) for f in found] == [(READS, "topic", "normal")]
    assert ignored == []
    found, _ = parse("!--no-agents-as-members--!", "description")
    assert [(f.tag, f.field) for f in found] == [(MEMBERS, "description")]


def test_several_tags_in_one_field():
    found, _ = parse("!--no-agent-reads--! and !--no-agent-thread-subscriptions--!", "topic")
    assert {f.tag for f in found} == {READS, SUBSCRIPTIONS}


def test_unicode_tag_characters_work_like_normal_ones():
    hidden = unicode_tag("!--no-agent-reads--!")
    found, ignored = parse(f"a visible topic{hidden}", "description")
    assert [(f.tag, f.form) for f in found] == [(READS, "unicode")]
    assert ignored == []
    assert unicode_tag("!--")[0] == "\U000e0021"  # the spec's own example


@pytest.mark.parametrize("text, why", [
    ("!--No-Agents--!", "wrong case"),
    ("!-- no-agents --!", "spaces inside"),
    ("!--no-robots--!", "unknown tag"),
    ("!--no-agents", "no closing"),
    ("!----!", "empty"),
])
def test_anything_else_between_markers_is_ignored_and_reported(text, why):
    found, ignored = parse(text, "topic")
    assert found == []
    assert len(ignored) == 1 and why in ignored[0].why


def test_a_stray_opener_doesnt_swallow_a_real_tag():
    found, ignored = parse("!-- !--no-agents--!", "topic")
    assert [f.tag for f in found] == ["no-agents"]
    assert [i.why for i in ignored] == ["opening `!--` with no closing `--!`"]


def test_unknown_unicode_tags_are_ignored_too():
    found, ignored = parse(unicode_tag("!--NO-AGENTS--!"), "topic")
    assert found == [] and ignored[0].form == "unicode"


def test_a_channel_has_a_tag_found_in_either_field():
    tagged("C1", topic="!--no-agent-reads--!", purpose=unicode_tag("!--no-agent-thread-subscriptions--!"))
    tags = rfc_tags.tags_for("C1")
    assert tags.rules == {READS, SUBSCRIPTIONS}
    assert {(f.tag, f.field, f.form) for f in tags.found} == {
        (READS, "topic", "normal"), (SUBSCRIPTIONS, "description", "unicode")}


def test_no_agents_means_exactly_the_three_tags():
    tagged("C1", topic="!--no-agents--!")
    assert rfc_tags.tags_for("C1").rules == {MEMBERS, READS, SUBSCRIPTIONS}


def test_dms_and_group_dms_never_have_tags():
    assert rfc_tags.tags_for("D123").rules == set()
    tagged("G1", topic="!--no-agents--!", is_mpim=True)
    assert rfc_tags.tags_for("G1").rules == set()


def test_a_channel_that_cant_be_read_has_unknown_tags_and_isnt_joined():
    rfc_tags.TEST_CHANNELS["C1"] = LookupError("channel_not_found")
    assert rfc_tags.tags_for("C1").known is False
    assert "won't join" in rfc_tags.join_error("C1")


def test_a_topic_change_takes_effect_after_forget():
    assert rfc_tags.tags_for("C1").rules == set()
    tagged("C1", topic="!--no-agent-reads--!")
    assert rfc_tags.tags_for("C1").rules == set()  # cached
    rfc_tags.forget("C1")
    assert rfc_tags.tags_for("C1").rules == {READS}


# --- asides -------------------------------------------------------------------------

@pytest.mark.parametrize("text, ignored", [
    (";; note to self", True),
    ("   ;;indented", True),
    ("aside ## not for you", True),
    ("ASIDE ## loud", True),
    ("## rfc i", True),
    ("#### h4 workaround", True),  # only because it starts with ##
    ("aside## no space", False),
    ("a ;; in the middle", False),
    ("# one hash", False),
    ("<@BOT1> ;; mentioned first", False),
])
def test_ignored_text(text, ignored):
    assert ignored_text(text) is ignored


@pytest.mark.parametrize("text", [";; <@BOT1> hi", "aside ## <@BOT1> hi"])
def test_an_aside_is_never_answered_even_when_it_mentions_coolton(ctx, text):  # noqa: F811
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_mention, \
         patch("listeners.events.message.run_agent_turn") as run_message:
        _mention(ctx, text=text)
        _msg(ctx, text=text, channel_type="im")
    run_mention.assert_not_called()
    run_message.assert_not_called()


def test_asides_stay_out_of_thread_context(monkeypatch):
    from thread_context import thread_history

    monkeypatch.setattr(thread_history, "_fetch_replies", lambda *a, **k: [
        {"ts": "1.0", "user": "U1", "text": "the question"},
        {"ts": "2.0", "user": "U2", "text": ";; private"},
        {"ts": "3.0", "user": "U2", "text": "aside ## also private"},
    ])
    monkeypatch.setattr(thread_history, "_to_model_message", lambda client, m, cache, own: m["text"])
    history = thread_history.build_thread_context(Mock(), "C1", "1.0")
    assert "the question" in str(history) and "private" not in str(history)


# --- no-agents-as-members -----------------------------------------------------------------

@pytest.fixture
def slack_posts(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append((url.rsplit("/", 1)[1], kwargs.get("json") or {}))
        return Mock(json=lambda: {"ok": True})

    monkeypatch.setattr(rfc_tags.requests, "post", post)
    from agent import stop_store

    monkeypatch.setattr(stop_store, "_stop_times", {})  # leaving stops a channel's runs
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp")
    monkeypatch.delenv("SLACK_CODE_CHANNEL_BOT_TOKEN", raising=False)
    return calls


def test_coolton_leaves_a_members_tagged_channel_without_a_word(slack_posts):
    tagged("C1", purpose="!--no-agents-as-members--!")
    assert rfc_tags.enforce("C1") and rfc_tags.enforce("C1")
    methods = [m for m, _ in slack_posts]
    assert "chat.postMessage" not in methods
    assert methods.count("conversations.leave") == 4  # bot and cooltonUser, each time


def test_the_code_channels_bot_leaves_too(slack_posts, monkeypatch):
    """The code channels app's bot is coolton's too: it used to stay in tagged channels."""
    monkeypatch.setenv("SLACK_CODE_CHANNEL_BOT_TOKEN", "xoxb-codechannels")
    seen = []
    monkeypatch.setattr(rfc_tags.requests, "post", lambda url, **k: seen.append(
        (url.rsplit("/", 1)[1], k["headers"]["Authorization"])) or Mock(json=lambda: {"ok": True}))
    tagged("C1", purpose="!--no-agents-as-members--!")
    rfc_tags.enforce("C1")
    assert ("conversations.leave", "Bearer xoxb-codechannels") in seen

    listing = {"ok": True, "channels": [{"id": "C3", "topic": {"value": "!--no-agents--!"}, "purpose": {"value": ""}}]}
    listed_with = []
    monkeypatch.setattr(rfc_tags.requests, "get", lambda url, **k: listed_with.append(k["headers"]["Authorization"])
                        or Mock(json=lambda: listing))
    rfc_tags.poll_memberships()
    assert "Bearer xoxb-codechannels" in listed_with


def test_a_mention_that_just_added_coolton_is_told_why_in_its_thread(slack_posts, monkeypatch):
    monkeypatch.setattr(rfc_tags, "JOIN_GRACE_SECONDS", 3600)  # the mention comes before the timer
    monkeypatch.setattr(rfc_tags.threading, "Timer", Mock())
    tagged("C1", topic="!--no-agents-as-members--!")
    rfc_tags.added("C1")
    assert rfc_tags.enforce("C1", mention={"ts": "5.5", "channel": "C1"})
    ((method, body),) = [(m, b) for m, b in slack_posts if m == "chat.postMessage"]
    assert body["thread_ts"] == "5.5" and "no-agents-as-members" in body["text"]
    # Only that mention: a later one (coolton has left) gets nothing.
    slack_posts.clear()
    rfc_tags.enforce("C1", mention={"ts": "6.6", "channel": "C1"})
    assert "chat.postMessage" not in [m for m, _ in slack_posts]


def test_a_mention_in_a_thread_is_answered_in_that_thread(slack_posts, monkeypatch):
    monkeypatch.setattr(rfc_tags, "JOIN_GRACE_SECONDS", 3600)
    monkeypatch.setattr(rfc_tags.threading, "Timer", Mock())
    tagged("C1", topic="!--no-agents-as-members--!")
    rfc_tags.added("C1")
    rfc_tags.enforce("C1", mention={"ts": "7.7", "thread_ts": "1.1"})
    (body,) = [b for m, b in slack_posts if m == "chat.postMessage"]
    assert body["thread_ts"] == "1.1"


def test_a_mention_when_coolton_wasnt_just_added_gets_no_line(slack_posts):
    tagged("C1", topic="!--no-agents-as-members--!")
    rfc_tags.enforce("C1", mention={"ts": "5.5"})
    assert "chat.postMessage" not in [m for m, _ in slack_posts]


def test_leaving_stops_runs_already_going_there(slack_posts, monkeypatch):
    from agent import stop_store

    monkeypatch.setattr(stop_store, "_stop_times", {})
    tagged("C1", topic="!--no-agents--!")
    rfc_tags.enforce("C1")
    assert stop_store.stop_requested_for("C1", "123.456", run_started_at=0)
    assert not stop_store.stop_requested_for("C2", "123.456", run_started_at=0)


def test_a_mention_in_a_members_tagged_channel_only_leaves(ctx, slack_posts):  # noqa: F811
    tagged("C123", topic="!--no-agents--!")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx)
    run_turn.assert_not_called()
    assert "conversations.leave" in [m for m, _ in slack_posts]


def test_stop_still_works_in_a_tagged_channel(ctx, slack_posts, monkeypatch):  # noqa: F811
    monkeypatch.setenv("COOLTON_BOT_ID", "BOT1")
    tagged("C123", topic="!--no-agents--!")
    with patch("listeners.events.app_mentioned.stop_thread") as stop:
        _mention(ctx, text="<@BOT1> !stop")
    stop.assert_called_once()


def test_never_joins_or_posts_in_a_members_tagged_channel():
    from agent.slack_access import check_api_call

    tagged("C1", topic="!--no-agents-as-members--!")
    assert "refused" in check_api_call("conversations.join", {"channel": "C1"}, "C9")
    assert "refused" in check_api_call("chat.postMessage", {"channel": "C1", "text": "hi"}, "C9")
    assert "refused" in check_api_call("conversations.setTopic", {"channel": "C1", "topic": "x"}, "C1")
    assert check_api_call("conversations.join", {"channel": "C2"}, "C9") is None


def test_cooltonuser_isnt_invited_into_a_members_tagged_channel(monkeypatch):
    from agent.ensure_coolton_user import ensure_coolton_user_in_channel

    monkeypatch.setenv("COOLTON_USER_ID", "UCU")
    client = Mock()
    client.conversations_members.return_value = {"ok": True, "members": []}
    tagged("C1", topic="!--no-agent-reads--!")  # reads only: joining is fine
    ensure_coolton_user_in_channel(client, "C1")
    client.conversations_invite.assert_called_once()
    client.reset_mock()
    tagged("C2", topic="!--no-agents-as-members--!")
    ensure_coolton_user_in_channel(client, "C2")
    client.conversations_invite.assert_not_called()


def test_added_to_a_tagged_channel_coolton_leaves(slack_posts, monkeypatch):
    from listeners.events.policy_membership import handle_member_joined_channel

    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    tagged("C1", topic="!--no-agents-as-members--!")
    handle_member_joined_channel(Mock(), {"user": "UBOT", "channel": "C1"}, Mock())
    assert "conversations.leave" in [m for m, _ in slack_posts]


def test_a_topic_change_event_is_acted_on(ctx, slack_posts):  # noqa: F811
    rfc_tags.tags_for("C123")  # cached, untagged
    tagged("C123", topic="!--no-agents-as-members--!")
    _msg(ctx, subtype="channel_topic", topic="!--no-agents-as-members--!")
    assert "conversations.leave" in [m for m, _ in slack_posts]


def test_the_poll_names_the_workspace_for_an_org_wide_install(slack_posts, monkeypatch):
    seen = []
    monkeypatch.setenv("SLACK_TEAM_ID", "T0266FRGM")
    monkeypatch.setattr(rfc_tags.requests, "get", lambda url, params=None, **k: seen.append(params) or Mock(
        json=lambda: {"ok": True, "channels": []}))
    rfc_tags.poll_memberships()
    assert seen and all(p["team_id"] == "T0266FRGM" for p in seen)


def test_the_poll_leaves_tagged_channels_it_finds(slack_posts, monkeypatch):
    listing = {"ok": True, "channels": [
        {"id": "C1", "topic": {"value": "!--no-agents--!"}, "purpose": {"value": ""}},
        {"id": "C2", "topic": {"value": "hi"}, "purpose": {"value": ""}},
    ]}
    monkeypatch.setattr(rfc_tags.requests, "get", lambda *a, **k: Mock(json=lambda: listing))
    assert rfc_tags.poll_memberships() == 2  # C1, once per identity
    assert rfc_tags.tags_for("C2").rules == set()


# --- no-agent-reads -----------------------------------------------------------------------

def test_reads_refused_elsewhere_and_allowed_for_the_invoking_thread():
    tagged("C1", topic="!--no-agent-reads--!")
    assert rfc_tags.read_error("C1", "C9", "", "5.0")                    # from another channel
    assert rfc_tags.read_error("C1", "C1", "", "5.0")                    # the whole channel
    assert rfc_tags.read_error("C1", "C1", "7.0", "5.0")                 # another thread
    assert rfc_tags.read_error("C1", "C1", "5.0", "5.0") is None         # the thread it was asked in


def test_reads_and_subscriptions_together_allow_only_mentions():
    tagged("C1", topic="!--no-agent-reads--! !--no-agent-thread-subscriptions--!")
    assert rfc_tags.read_error("C1", "C1", "5.0", "5.0")
    with patch.dict("os.environ", {"COOLTON_BOT_ID": "BOT1"}):
        assert rfc_tags.context_allowed("C1", {"text": "<@BOT1> hi"})
        assert not rfc_tags.context_allowed("C1", {"text": "just chatting"})
    tagged("C2", topic="!--no-agent-reads--!")
    assert rfc_tags.context_allowed("C2", {"text": "just chatting"})


def test_history_tools_refuse_a_reads_tagged_channel(monkeypatch):
    from agent.slack_access import channel_read_error
    from agent.tools import slack_search

    tagged("C1", topic="!--no-agent-reads--!")
    monkeypatch.setattr(slack_search, "assert_readable_channel", lambda *a: None)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
    assert "no-agent-reads" in slack_search.read_conversation_history("C1", current_channel_id="C9")
    assert channel_read_error("C1", "C1", "", "5.0")
    assert channel_read_error("C1", "C1", content=False) is None  # metadata stays readable


def test_search_drops_reads_tagged_channels(monkeypatch):
    from agent.tools import slack_search

    tagged("C1", topic="!--no-agent-reads--!")
    matches = [
        {"channel": {"id": "C1", "name": "quiet", "is_private": False}, "text": "secret", "ts": "1"},
        {"channel": {"id": "C2", "name": "open", "is_private": False}, "text": "public", "ts": "2"},
        {"channel": {"id": "C2", "name": "open", "is_private": False}, "text": ";; aside", "ts": "3"},
    ]
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp")
    monkeypatch.setattr(slack_search.requests, "get", lambda *a, **k: Mock(
        json=lambda: {"ok": True, "messages": {"matches": matches}}))
    result = slack_search.search_slack_messages("anything", current_channel_id="C1")
    assert "public" in result and "secret" not in result and "aside" not in result


def test_a_file_only_in_reads_tagged_channels_isnt_read():
    from agent.slack_access import file_info_read_error

    tagged("C1", topic="!--no-agent-reads--!")
    assert file_info_read_error({"channels": ["C1"]}, "C9", "U1")
    assert file_info_read_error({"channels": ["C1", "C2"]}, "C9", "U1") is None


# --- no-agent-thread-subscriptions -------------------------------------------------------

def test_join_thread_is_refused():
    from agent.leave_thread_store import is_thread_engaged, join_thread

    tagged("C1", purpose="!--no-agent-thread-subscriptions--!")
    assert "topic or description" in join_thread("C1", "1.0")
    assert not is_thread_engaged("C1", "1.0")


def test_a_starter_mention_doesnt_subscribe_but_is_answered(ctx):  # noqa: F811
    tagged("C123", topic="!--no-agent-thread-subscriptions--!")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.join_thread") as join_thread:
        _mention(ctx, ts="1.1")
    run_turn.assert_called_once()
    join_thread.assert_not_called()


def test_a_thread_joined_before_the_tag_isnt_followed_any_more(ctx):  # noqa: F811
    tagged("C123", topic="!--no-agent-thread-subscriptions--!")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=True):
        _msg(ctx, thread_ts="1.0", ts="2.0")
    run_turn.assert_not_called()


# --- precedence and the diagnostic -------------------------------------------------------------

def test_tags_never_make_a_usergroup_ping_an_invocation(ctx):  # noqa: F811
    tagged("C123", topic="!--no-agent-reads--!")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=True):
        _msg(ctx, text="<!subteam^S1> look", thread_ts="1.0", ts="2.0")
    run_turn.assert_not_called()


def test_rfc_report_names_tags_fields_rules_and_ignored():
    tagged("C1", topic="!--no-agent-reads--! !--Bogus--!", purpose=unicode_tag("!--no-agent-thread-subscriptions--!"))
    text = rfc_tags.report("C1")
    assert "`!--no-agent-reads--!` in the topic (normal characters)" in text
    assert "`!--no-agent-thread-subscriptions--!` in the description (Unicode tag characters)" in text
    assert "except those that mention it" in text
    assert "`!--Bogus--!` in the topic: unknown tag" in text
    assert "DM" in rfc_tags.report("D1")


def test_rfc_is_a_command():
    from listeners.commands import parse_command

    assert parse_command("<@BOT1> !rfc", "BOT1") == "!rfc"
