from unittest.mock import Mock

import pytest

from listeners.events.app_mentioned import handle_app_mentioned
from listeners.events.message import handle_message
from agent.admin_alerts import MAINTAINER_ID as ADMIN_ID


@pytest.fixture
def ctx(monkeypatch):
    client = Mock()
    say = Mock()
    say_stream = Mock()
    logger = Mock()
    context = Mock()
    context.channel_id = "C123"
    context.user_id = "U1"
    context.user_token = "xoxp-user"

    monkeypatch.setattr("thread_context.thread_history.build_thread_context", Mock(return_value=["ctx"]))
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
    monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)

    return SimpleCtx(client, context, say, say_stream, logger)


class SimpleCtx:
    def __init__(self, client, context, say, say_stream, logger):
        self.client = client
        self.context = context
        self.say = say
        self.say_stream = say_stream
        self.logger = logger


def _msg(ctx, **event):
    defaults = {
        "type": "message",
        "text": "hello",
        "ts": "111.111",
        "channel": "C123",
    }
    defaults.update(event)
    handle_message(
        client=ctx.client,
        context=ctx.context,
        event=defaults,
        logger=ctx.logger,
        say=ctx.say,
        say_stream=ctx.say_stream,
        set_status=None,
    )


def _mention(ctx, **event):
    defaults = {
        "type": "app_mention",
        "text": "<@BOT1> hello",
        "ts": "111.111",
        "channel": "C123",
    }
    defaults.update(event)
    handle_app_mentioned(
        client=ctx.client,
        context=ctx.context,
        event=defaults,
        logger=ctx.logger,
        say=ctx.say,
        say_stream=ctx.say_stream,
        set_status=None,
    )


@pytest.mark.parametrize("sender", [{"bot_id": "B123"}, {"app_id": "A123"}])  # a bot, or an app's user token
def test_message_skips_bot_and_app_messages(ctx, sender):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im", **sender)  # a DM, which would otherwise always get a turn
        run_turn.assert_not_called()


@pytest.mark.parametrize("admins, coolton_user, answered", [
    (("U1",), "UCOOLTONUSER", True),  # an admin testing coolton through an MCP client
    ((), "UCOOLTONUSER", False),  # anyone else posting through an app
    (("U1",), "U1", False),  # cooltonUser's own posts, even if it's listed as an admin
])
def test_an_admins_app_posted_message_is_answered(ctx, monkeypatch, admins, coolton_user, answered):
    from unittest.mock import patch

    monkeypatch.setattr("agent.admin_alerts.ADMIN_USER_IDS", admins)
    monkeypatch.setenv("COOLTON_USER_ID", coolton_user)
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im", app_id="A123", user="U1")
    assert run_turn.called is answered
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im", app_id="A123", bot_id="B1", user="U1")  # a bot post never counts
    run_turn.assert_not_called()


def test_message_skips_hardcoded_channel(ctx, monkeypatch):
    ctx.context.channel_id = "C06QV2T1P4G"
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx)
        run_turn.assert_not_called()


@pytest.mark.parametrize("subtype, answered", [
    ("file_share", True), ("thread_broadcast", True), ("message_changed", False), ("channel_join", False),
])
def test_message_answers_a_message_with_a_file_but_not_an_edit(ctx, monkeypatch, subtype, answered):
    """Every subtype used to be dropped, so a DM with a screenshot attached got no answer."""
    from unittest.mock import patch

    monkeypatch.setattr("listeners.events.message.is_thread_engaged", lambda *a: True)
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=False), \
         patch("agent.tools.vision.download_attached_images", return_value=[]):
        _msg(ctx, channel_type="im", subtype=subtype)
        assert run_turn.called is answered


def test_message_mentions_are_handled_by_app_mentioned(monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("os.environ.get", side_effect=lambda k, d=None: {"COOLTON_BOT_ID": "BOT1"}.get(k, d)):
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "C123"
        context.user_id = "U1"
        event = {"type": "message", "text": "hi <@BOT1> there", "ts": "111.111"}
        handle_message(client, context, event, logger, say, say_stream, None)
        run_turn.assert_not_called()


def test_message_dm_mention_is_not_dropped(monkeypatch):
    """The "mentions are owned by app_mentioned" guard must not apply to DMs — Slack
    never emits an app_mention event for a DM, so a DM containing "<@BOT_ID> ..."
    would otherwise be silently dropped by both handlers (previously reported: !stop
    and every other message ignored when the bot was pinged inside a DM)."""
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=True), \
         patch("os.environ.get", side_effect=lambda k, d=None: {"COOLTON_BOT_ID": "BOT1"}.get(k, d)):
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = "U1"
        context.user_token = "xoxp-user"
        monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
        monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)
        event = {
            "type": "message", "text": "<@BOT1> hi there", "ts": "111.111",
            "channel_type": "im",
        }
        handle_message(client, context, event, logger, say, say_stream, None)
        run_turn.assert_called_once()


def test_message_stop_requests_halt_in_dm(monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = "U1"
        event = {"type": "message", "text": "!stop", "ts": "111.111", "channel_type": "im"}
        handle_message(client, context, event, logger, say, say_stream, None)
        request_stop.assert_called_once_with("D123", "111.111")
        say.assert_called_once()
        run_turn.assert_not_called()


def test_message_embedded_stop_word_in_dm_does_not_halt(monkeypatch):
    """A normal prompt that merely contains the word "!stop" (not the whole
    message) must never be treated as a stop command, even in a DM."""
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop, \
         patch("listeners.events.message.is_thread_engaged", return_value=True):
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = "U1"
        context.user_token = "xoxp-user"
        monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
        monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)
        event = {"type": "message", "text": "please !stop now", "ts": "111.111", "channel_type": "im"}
        handle_message(client, context, event, logger, say, say_stream, None)
        request_stop.assert_not_called()
        run_turn.assert_called_once()


def test_message_skips_top_level_channel_messages(ctx, monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="channel")  # no thread_ts
        run_turn.assert_not_called()


def test_message_skips_unengaged_thread(ctx, monkeypatch):

    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=False):
        _msg(ctx, channel_type="channel", thread_ts="1.1")
        run_turn.assert_not_called()


def test_message_engages_in_dm(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im")
        run_turn.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        assert kwargs["channel_id"] == "C123"
        assert kwargs["thread_ts"] == "111.111"
        assert kwargs["user_id"] == "U1"
        assert kwargs["user_token"] == "xoxp-user"
        assert kwargs["text"] == "hello"
        assert kwargs["message_ts"] == "111.111"


def test_message_steers_into_active_run_instead_of_starting_a_new_one(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue_steering:
        _msg(ctx, channel_type="im", text="also check the other thing")

        run_turn.assert_not_called()
        queue_steering.assert_called_once_with("C123", "111.111", "also check the other thing", "U1", "111.111")
        ctx.client.reactions_add.assert_called_once_with(
            channel="C123", timestamp="111.111", name="white_check_mark"
        )


def test_message_does_not_steer_when_no_run_is_active(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=False):
        _msg(ctx, channel_type="im")

        run_turn.assert_called_once()
        ctx.client.reactions_add.assert_not_called()


# ---------------------------------------------------------------------------
# handle_app_mentioned
# ---------------------------------------------------------------------------


def test_app_mentioned_skips_hardcoded_channel(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        ctx.context.channel_id = "C06QV2T1P4G"
        _mention(ctx)
        run_turn.assert_not_called()


def test_app_mentioned_ignores_hashtag_prefix(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="## agenda")
        run_turn.assert_not_called()


def test_app_mentioned_stop(ctx):

    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _mention(ctx, text="!stop")
        request_stop.assert_called_once_with("C123", "111.111")
        ctx.say.assert_called_once()
        run_turn.assert_not_called()


def test_app_mentioned_starter_mention_joins_thread(ctx):

    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.join_thread") as join_thread, \
         patch("listeners.events.app_mentioned.ensure_coolton_user_in_channel"):
        _mention(ctx, text="<@BOT1> hi", ts="1.1", thread_ts="1.1")
        join_thread.assert_called_once_with("C123", "1.1")
        run_turn.assert_called_once()


def test_app_mentioned_steers_into_active_run_instead_of_starting_a_new_one(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.ensure_coolton_user_in_channel"), \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue_steering:
        _mention(ctx, text="<@BOT1> also check the other thing", ts="1.1", thread_ts="1.1")

        run_turn.assert_not_called()
        queue_steering.assert_called_once_with("C123", "1.1", "<@BOT1> also check the other thing", "U1", "1.1")
        ctx.client.reactions_add.assert_called_once_with(
            channel="C123", timestamp="1.1", name="white_check_mark"
        )


def test_app_mentioned_does_not_steer_when_no_run_is_active(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.ensure_coolton_user_in_channel"), \
         patch("listeners.events.app_mentioned.join_thread"), \
         patch("listeners.events.shared.is_run_active", return_value=False):
        _mention(ctx, text="<@BOT1> hi", ts="1.1", thread_ts="1.1")

        run_turn.assert_called_once()
        ctx.client.reactions_add.assert_not_called()


def test_app_mentioned_mid_thread_mention_does_not_join(ctx):

    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.join_thread") as join_thread:
        _mention(ctx, text="<@BOT1> hi", ts="111.111", thread_ts="1.1")
        join_thread.assert_not_called()
        run_turn.assert_called_once()


def test_app_mentioned_empty_ping_runs_a_turn_with_thread_context_prefilled(ctx):
    """A bare "@coolton" with no text used to short-circuit to a hardcoded canned
    greeting and never touch history at all. It should run a real turn instead, with
    the thread's existing context prefilled if there is any, so the model can respond
    to what's actually going on rather than a generic string."""
    from unittest.mock import patch

    store = Mock(get_history=Mock(return_value=None))
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.conversation_store", store):
        _mention(ctx, text="<@BOT1>", ts="111.111", thread_ts="1.1")
        run_turn.assert_called_once()
        assert run_turn.call_args.kwargs["history"] == ["ctx"]  # from build_thread_context, mocked in ctx fixture
    ctx.say.assert_not_called()


def test_app_mentioned_builds_thread_context_when_history_none(ctx):
    import thread_context.thread_history as th

    from unittest.mock import patch

    store = Mock(get_history=Mock(return_value=None))

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.conversation_store", store):
        _mention(ctx, text="<@BOT1> hi", ts="111.111", thread_ts="1.1")
        th.build_thread_context.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        assert kwargs["history"] == ["ctx"]


def test_app_mentioned_uses_existing_history(ctx):
    from unittest.mock import patch

    store = Mock(get_history=Mock(return_value=["old-history"]))

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.conversation_store", store), \
         patch("thread_context.thread_history.build_thread_context") as build_ctx:
        _mention(ctx, text="<@BOT1> hi")
        build_ctx.assert_not_called()
        assert run_turn.call_args.kwargs["history"] == ["old-history"]


@pytest.mark.parametrize("sender", [
    {"bot_id": "B123"}, {"app_id": "A123"},  # a bot, or an app's user token
    {"subtype": "document_mention"}, {"document_mention": {"file_id": "F1"}},  # Slack's post about a canvas mention
])
def test_app_mentioned_skips_bots_apps_and_canvas_mentions(ctx, sender):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, **sender)
    run_turn.assert_not_called()
    ctx.say.assert_not_called()


# ---------------------------------------------------------------------------
# Policy opt-in: only fires for messages coolton would actually answer
# ---------------------------------------------------------------------------


def _no_consent(monkeypatch):
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: False)
    monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)


def test_message_non_consenting_user_in_unengaged_thread_gets_no_opt_in(ctx, monkeypatch):
    _no_consent(monkeypatch)
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=False):
        _msg(ctx, channel_type="channel", thread_ts="1.1")
    ctx.say.assert_not_called()
    run_turn.assert_not_called()


def test_message_non_consenting_user_top_level_channel_gets_no_opt_in(ctx, monkeypatch):
    _no_consent(monkeypatch)
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="channel")
    ctx.say.assert_not_called()
    run_turn.assert_not_called()


def test_message_non_consenting_user_in_dm_gets_opt_in(ctx, monkeypatch):
    _no_consent(monkeypatch)
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("agent.policy_consent.save_pending", return_value="pending-1") as save_pending, \
         patch("agent.policy_consent.build_opt_in_blocks", return_value=[]) as build_blocks:
        _msg(ctx, channel_type="im")
    run_turn.assert_not_called()
    ctx.say.assert_called_once()
    text = ctx.say.call_args.kwargs["text"]
    assert "you need to opt in to the Coolton policy" in text
    assert "please opt in" not in text
    save_pending.assert_called_once()
    build_blocks.assert_called_once_with("pending-1")


def test_app_mentioned_non_consenting_user_gets_opt_in(ctx, monkeypatch):
    _no_consent(monkeypatch)
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("agent.policy_consent.save_pending", return_value="pending-1") as save_pending, \
         patch("agent.policy_consent.build_opt_in_blocks", return_value=[]) as build_blocks:
        _mention(ctx, text="<@BOT1> hi")
    run_turn.assert_not_called()
    ctx.say.assert_called_once()
    text = ctx.say.call_args.kwargs["text"]
    assert "you need to opt in to the Coolton policy" in text
    save_pending.assert_called_once()
    build_blocks.assert_called_once_with("pending-1")


def test_app_mentioned_stop_works_without_consent(ctx, monkeypatch):
    _no_consent(monkeypatch)
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _mention(ctx, text="!stop")
    request_stop.assert_called_once_with("C123", "111.111")
    ctx.say.assert_called_once()
    assert "stopping" in ctx.say.call_args.kwargs["text"]
    run_turn.assert_not_called()


# ---------------------------------------------------------------------------
# Rule 1: Double-hash (##) convention - blocks everything including mentions
# ---------------------------------------------------------------------------


def test_message_ignores_double_hash_in_dm(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="## internal note", channel_type="im")
        run_turn.assert_not_called()


def test_app_mentioned_ignores_double_hash_even_with_mention(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="## agenda <@BOT1>")
        run_turn.assert_not_called()


def test_message_double_hash_blocks_stop_command_in_dm(ctx, monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _msg(ctx, text="## !stop", channel_type="im")
        request_stop.assert_not_called()
        run_turn.assert_not_called()


# ---------------------------------------------------------------------------
# Rule 2: Thread stop command (@bot !stop)
# ---------------------------------------------------------------------------


def test_app_mentioned_stop_in_thread(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setenv("COOLTON_BOT_ID", "BOT1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _mention(ctx, text="<@BOT1> !stop", ts="111.111", thread_ts="1.1")
        request_stop.assert_called_once_with("C123", "1.1")
        ctx.say.assert_called_once()
        run_turn.assert_not_called()


def test_app_mentioned_embedded_stop_word_does_not_halt(ctx, monkeypatch):
    """A mention that merely mentions the word "!stop" mid-sentence must not halt —
    only a mention whose remaining content, once the mention itself is stripped, is
    exactly "!stop"."""
    from unittest.mock import patch

    monkeypatch.setenv("COOLTON_BOT_ID", "BOT1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _mention(ctx, text="<@BOT1> what does !stop do?", ts="111.111", thread_ts="1.1")
        request_stop.assert_not_called()
        run_turn.assert_called_once()


def test_message_stop_in_dm_only(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setenv("COOLTON_BOT_ID", "BOT1")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _msg(ctx, text="<@BOT1> !stop", channel_type="im")
        request_stop.assert_called_once_with("C123", "111.111")
        ctx.say.assert_called_once()
        run_turn.assert_not_called()


def test_message_stop_ignored_in_channel_without_mention(ctx, monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _msg(ctx, text="please !stop now", channel_type="channel", thread_ts="1.1")
        request_stop.assert_not_called()
        run_turn.assert_not_called()


# ---------------------------------------------------------------------------
# Rule 3: Ping group mentions without direct bot mention
# ---------------------------------------------------------------------------


def test_message_ignores_at_channel_without_bot_mention(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="<!channel> hello everyone", channel_type="im")
        run_turn.assert_not_called()


def test_message_ignores_user_group_without_bot_mention(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="<!subteam^S123|team> please review", channel_type="im")
        run_turn.assert_not_called()


def test_app_mentioned_ping_group_allowed(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="<@BOT1> <!channel> important!")
        run_turn.assert_called_once()


# ---------------------------------------------------------------------------
# Rule 4: Angle-bracket (<>) convention - blocks unless explicit @-mention
# ---------------------------------------------------------------------------


def test_message_ignores_angle_brackets_in_dm(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="<> ignore me", channel_type="im")
        run_turn.assert_not_called()


def test_message_ignores_html_escaped_angle_brackets(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        # Slack HTML-escapes literal angle brackets: a user-typed "<>" arrives
        # as "&lt;&gt;". Regression test for the production bug.
        _msg(ctx, text="&lt;&gt; if you can see this, reply with: 3ee7d3c6", channel_type="im")
        run_turn.assert_not_called()


def test_app_mentioned_angle_brackets_allowed_with_mention(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="<> <@BOT1> hello")
        run_turn.assert_called_once()


# ---------------------------------------------------------------------------
# Edge cases: whitespace, case, messages that should still process
# ---------------------------------------------------------------------------


def test_message_processes_normal_message_in_engaged_thread(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_thread_engaged", return_value=True):
        _msg(ctx, text="hello there", channel_type="channel", thread_ts="1.1")
        run_turn.assert_called_once()


def test_message_processes_whitespace_before_double_hash(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="  ## still blocked", channel_type="im")
        run_turn.assert_not_called()


def test_message_processes_whitespace_before_angle_brackets(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, text="  <> still blocked", channel_type="im")
        run_turn.assert_not_called()


        # Only exact <> prefix is blocked, not case variations
        # <> is literal characters, not case-sensitive


# ---------------------------------------------------------------------------
# !ban / !unban
# ---------------------------------------------------------------------------


def test_message_dm_ban_by_admin_applies_and_reacts(monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.apply_ban_command") as apply_ban:
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = ADMIN_ID
        event = {
            "type": "message", "text": "!ban <@U999> being annoying",
            "ts": "111.111", "channel_type": "im",
        }
        handle_message(client, context, event, logger, say, say_stream, None)
        apply_ban.assert_called_once_with(client, "ban", "U999", "being annoying")
        client.reactions_add.assert_called_once_with(channel="D123", timestamp="111.111", name="white_check_mark")
        run_turn.assert_not_called()


def test_message_dm_ban_by_non_admin_is_silently_ignored(monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.apply_ban_command") as apply_ban:
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = "U_SOME_RANDOM_USER"
        event = {
            "type": "message", "text": "!ban <@U999> being annoying",
            "ts": "111.111", "channel_type": "im",
        }
        handle_message(client, context, event, logger, say, say_stream, None)
        apply_ban.assert_not_called()
        client.reactions_add.assert_not_called()
        say.assert_not_called()
        run_turn.assert_not_called()


def test_message_dm_unban_by_admin_applies(monkeypatch):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.apply_ban_command") as apply_ban:
        client, context, say, say_stream, logger = Mock(), Mock(), Mock(), Mock(), Mock()
        context.channel_id = "D123"
        context.user_id = ADMIN_ID
        event = {
            "type": "message", "text": "!unban <@U999>",
            "ts": "111.111", "channel_type": "im",
        }
        handle_message(client, context, event, logger, say, say_stream, None)
        apply_ban.assert_called_once_with(client, "unban", "U999", "")
        run_turn.assert_not_called()


def test_app_mentioned_ban_by_admin_applies_and_reacts(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.apply_ban_command") as apply_ban:
        ctx.context.user_id = ADMIN_ID
        _mention(ctx, text="!ban <@U999> spamming")
        apply_ban.assert_called_once_with(ctx.client, "ban", "U999", "spamming")
        ctx.client.reactions_add.assert_called_once_with(channel="C123", timestamp="111.111", name="white_check_mark")
        run_turn.assert_not_called()


def test_app_mentioned_ban_by_non_admin_is_silently_ignored(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.apply_ban_command") as apply_ban:
        ctx.context.user_id = "U_SOME_RANDOM_USER"
        _mention(ctx, text="!ban <@U999> spamming")
        apply_ban.assert_not_called()
        ctx.client.reactions_add.assert_not_called()
        ctx.say.assert_not_called()
        run_turn.assert_not_called()


# ---------------------------------------------------------------------------
# Ban enforcement: a banned user gets nothing at all, even mid-active-run
# (steering) or via !stop — both bypass run_agent_turn's own is_banned() check.
# ---------------------------------------------------------------------------


def test_message_banned_user_gets_nothing_even_in_dm(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im", text="hello")
        run_turn.assert_not_called()
        ctx.say.assert_not_called()


def test_message_banned_user_cannot_steer_an_active_run(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue_steering:
        _msg(ctx, channel_type="im", text="do something else")
        run_turn.assert_not_called()
        queue_steering.assert_not_called()
        ctx.client.reactions_add.assert_not_called()


def test_message_banned_user_cannot_stop(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _msg(ctx, channel_type="im", text="!stop")
        request_stop.assert_not_called()
        ctx.say.assert_not_called()
        run_turn.assert_not_called()


def test_app_mentioned_banned_user_gets_nothing(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="<@BOT1> hello")
        run_turn.assert_not_called()
        ctx.say.assert_not_called()


def test_app_mentioned_banned_user_cannot_steer_an_active_run(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue_steering:
        _mention(ctx, text="<@BOT1> also check this", ts="1.1", thread_ts="1.1")
        run_turn.assert_not_called()
        queue_steering.assert_not_called()
        ctx.client.reactions_add.assert_not_called()


def test_app_mentioned_banned_user_cannot_stop(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U1")
    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop:
        _mention(ctx, text="!stop")
        request_stop.assert_not_called()
        ctx.say.assert_not_called()
        run_turn.assert_not_called()


def test_message_non_banned_user_is_unaffected(ctx, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.ban_store.is_banned", lambda uid: uid == "U_SOMEONE_ELSE")
    with patch("listeners.events.message.run_agent_turn") as run_turn:
        _msg(ctx, channel_type="im", text="hello")
        run_turn.assert_called_once()


# ---------------------------------------------------------------------------
# Code channels (agent.code_channel_store) — a channel-level message in a code
# channel is answered as if mentioned, at thread_ts="" (channel level).
# ---------------------------------------------------------------------------


def test_message_at_channel_level_in_code_channel_runs_a_turn(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_code_channel", return_value=True):
        _msg(ctx, channel_type="channel", text="continue the build")  # no thread_ts, no mention
        run_turn.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        assert kwargs["channel_id"] == "C123"
        assert kwargs["thread_ts"] == ""
        assert kwargs["user_id"] == "U1"


def test_message_at_channel_level_in_a_normal_channel_still_returns_early(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_code_channel", return_value=False):
        _msg(ctx, channel_type="channel", text="continue the build")
        run_turn.assert_not_called()


def test_message_threaded_reply_in_code_channel_still_needs_engagement(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_code_channel", return_value=True), \
         patch("listeners.events.message.is_thread_engaged", return_value=False):
        _msg(ctx, channel_type="channel", thread_ts="1.1", text="reply in a thread")
        run_turn.assert_not_called()


def test_message_bare_stop_at_code_channel_level_halts(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.request_stop") as request_stop, \
         patch("listeners.events.message.is_code_channel", return_value=True):
        _msg(ctx, channel_type="channel", text="!stop")
        request_stop.assert_called_once_with("C123", "")
        ctx.say.assert_called_once()
        run_turn.assert_not_called()


def test_message_steers_at_code_channel_level_when_a_run_is_active(ctx):
    from unittest.mock import patch

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.message.is_code_channel", return_value=True), \
         patch("listeners.events.shared.is_run_active", return_value=True), \
         patch("listeners.events.shared.queue_steering_message") as queue_steering:
        _msg(ctx, channel_type="channel", text="also do this")
        run_turn.assert_not_called()
        queue_steering.assert_called_once_with("C123", "", "also do this", "U1", "111.111")


def test_mention_at_channel_level_in_code_channel_uses_empty_thread_ts_and_does_not_join(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.join_thread") as join_thread, \
         patch("listeners.events.app_mentioned.ensure_coolton_user_in_channel"), \
         patch("listeners.events.app_mentioned.is_code_channel", return_value=True):
        _mention(ctx, text="<@BOT1> hi", ts="1.1")  # no thread_ts: channel-level mention
        run_turn.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        assert kwargs["thread_ts"] == ""
        join_thread.assert_not_called()


def test_mention_threaded_in_code_channel_still_joins_normally(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.join_thread") as join_thread, \
         patch("listeners.events.app_mentioned.ensure_coolton_user_in_channel"), \
         patch("listeners.events.app_mentioned.is_code_channel", return_value=True):
        _mention(ctx, text="<@BOT1> hi", ts="1.1", thread_ts="1.1")
        run_turn.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        assert kwargs["thread_ts"] == "1.1"
        join_thread.assert_called_once_with("C123", "1.1")


def test_mention_in_dm_ignores_code_channel_check(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.is_code_channel", return_value=True) as is_code_channel:
        _mention(ctx, text="<@BOT1> hi", ts="1.1", channel_type="im")
        run_turn.assert_called_once()
        kwargs = run_turn.call_args.kwargs
        # A DM is never a code channel's channel-level conversation — its own
        # thread_ts (the message ts) is used regardless of is_code_channel.
        assert kwargs["thread_ts"] == "1.1"
        is_code_channel.assert_not_called()


def test_app_mentioned_appends_unseen_thread_messages_to_existing_history(ctx):
    from unittest.mock import patch

    store = Mock(get_history=Mock(return_value=["old-history"]), get_last_seen_ts=Mock(return_value="100.000"))

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn, \
         patch("listeners.events.app_mentioned.conversation_store", store), \
         patch("thread_context.thread_history.build_unseen_messages", return_value=["header", "unseen"]) as unseen:
        _mention(ctx, text="<@BOT1> thoughts?", ts="111.111", thread_ts="1.1")

    unseen.assert_called_once()
    assert unseen.call_args.args[3] == "100.000"
    assert unseen.call_args.kwargs["exclude_ts"] == "111.111"
    assert run_turn.call_args.kwargs["history"] == ["old-history", "header", "unseen"]


# ---------------------------------------------------------------------------
# !help / !connections — answered ephemerally, never start a turn
# ---------------------------------------------------------------------------


def test_app_mentioned_help_replies_ephemerally_without_a_turn(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="!help")
    run_turn.assert_not_called()
    kwargs = ctx.client.chat_postEphemeral.call_args.kwargs
    assert kwargs["user"] == "U1" and kwargs["channel"] == "C123"
    assert "!connections" in kwargs["text"] and "!stop" in kwargs["text"]


def test_message_connections_in_dm_lists_the_users_setup(monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr("agent.mcp_health.get_cached_health", lambda: {"healthy": False, "last_detail": "timeout"})
    monkeypatch.setattr("agent.mcp_server_store.get_user_servers", lambda uid: [{"id": "m1", "name": "Notion", "url": "https://mcp.notion.com/mcp"}])
    monkeypatch.setattr("agent.byok_store.get_user_endpoints", lambda uid: [{"id": "e1", "name": "mine", "model": "gpt-x"}])
    monkeypatch.setattr("agent.byok_store.get_text_endpoint_id", lambda uid: "e1")
    monkeypatch.setattr("agent.byok_store.get_image_endpoint_id", lambda uid: None)

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        client, context = Mock(), Mock(channel_id="D123", user_id="U1")
        handle_message(client, context, {"type": "message", "text": "!connections", "ts": "1.1", "channel_type": "im"}, Mock(), Mock(), Mock(), None)
    run_turn.assert_not_called()
    text = client.chat_postEphemeral.call_args.kwargs["text"]
    assert "Slack MCP server: down (timeout)" in text
    assert "Notion" in text and "Context7" in text
    assert "`gpt-x`, used for text" in text


def test_help_mentioned_mid_sentence_is_a_normal_prompt(ctx):
    from unittest.mock import patch

    with patch("listeners.events.app_mentioned.run_agent_turn") as run_turn:
        _mention(ctx, text="<@BOT1> what does !help do?")
    run_turn.assert_called_once()
    ctx.client.chat_postEphemeral.assert_not_called()


def test_a_deployments_private_hooks_get_the_message_and_cant_break_it(ctx, monkeypatch):
    import sys
    import threading
    import types

    from listeners.events import shared

    seen = threading.Event()

    def on_message(event):
        seen.set()
        raise RuntimeError("broken hook")

    def hold_turn(client, event, channel_id, thread_ts):
        if event["ts"] == "333.333":
            raise RuntimeError("broken hook")
        return event["ts"] == "222.222"

    hooks = types.SimpleNamespace(on_message=on_message, hold_turn=Mock(side_effect=hold_turn))
    monkeypatch.setitem(sys.modules, "private_hooks", hooks)
    monkeypatch.setattr(shared, "_private_hooks", None)
    monkeypatch.setattr("listeners.events.app_mentioned.run_agent_turn", run := Mock())
    _mention(ctx)
    assert seen.wait(5) and run.call_count == 1

    _mention(ctx, ts="222.222")  # held: the hook answers it itself
    assert run.call_count == 1
    _mention(ctx, ts="333.333")  # a failing hook holds nothing
    assert run.call_count == 2

    # A steer into a running turn is never held.
    monkeypatch.setattr("listeners.events.shared.is_run_active", lambda *a: True)
    monkeypatch.setattr("listeners.events.shared.queue_steering_message", steer := Mock())
    _mention(ctx, ts="555.555", thread_ts="111.111")
    assert steer.called and hooks.hold_turn.call_count == 3

    # Without the file (the repo has none), messages are handled the same.
    monkeypatch.setattr("listeners.events.shared.is_run_active", lambda *a: False)
    monkeypatch.setitem(sys.modules, "private_hooks", None)
    monkeypatch.setattr(shared, "_private_hooks", None)
    _mention(ctx, ts="444.444")
    assert run.call_count == 3 and shared._private_hooks is False


def test_a_deployments_private_hooks_listeners_come_before_the_catch_all(monkeypatch):
    """Seen live: a button the hook registered did nothing, because listeners.actions'
    catch-all for unhandled clicks was registered first and Bolt runs only the first match."""
    import sys
    import types

    from listeners import register_listeners
    from listeners.events import shared

    order = []
    monkeypatch.setitem(sys.modules, "private_hooks", types.SimpleNamespace(register=lambda app: order.append("hooks")))
    monkeypatch.setattr(shared, "_private_hooks", None)
    app = Mock()
    app.action.side_effect = lambda matcher: order.append("action") or (lambda fn: fn)
    register_listeners(app)
    assert order[0] == "hooks"


@pytest.mark.parametrize("for_coolton", [True, False])
def test_message_in_a_followed_thread_runs_a_turn_only_if_it_is_for_coolton(ctx, monkeypatch, for_coolton):
    """agent.relevance_gate: people talking among themselves in a thread coolton
    follows don't start turns; a DM is never checked."""
    from unittest.mock import patch

    checked = []
    monkeypatch.setattr("agent.relevance_gate.should_answer", lambda *a, **k: checked.append(a[1:3]) or for_coolton)
    monkeypatch.setattr("listeners.events.message.is_thread_engaged", lambda *a: True)
    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=False), \
         patch("agent.active_runs.is_run_active", return_value=False), \
         patch("agent.tools.vision.download_attached_images", return_value=[]):
        _msg(ctx, thread_ts="100.000", channel_type="channel")
        assert run_turn.called is for_coolton
        assert checked == [("C123", "100.000")]
        run_turn.reset_mock()
        _msg(ctx, channel="D1", channel_type="im")
        assert run_turn.called and len(checked) == 1


@pytest.mark.parametrize("admins, held", [(("U1",), False), ((), True)])
def test_dont_flag_marker_skips_private_hooks_only_for_admins(monkeypatch, admins, held):
    from unittest.mock import Mock

    from listeners.events import shared

    hooks = Mock()
    hooks.hold_turn.return_value = True
    monkeypatch.setattr(shared, "_load_private_hooks", lambda: hooks)
    monkeypatch.setattr("agent.admin_alerts.ADMIN_USER_IDS", admins)
    event = {"user": "U1", "text": "hi coolton [!dontflagthis]"}
    assert shared.held_by_private_hooks(Mock(), event, "C1", "1.1") is held
    assert shared.strip_dont_flag(event["text"]) == "hi coolton"


def test_commands_parse_with_the_dont_flag_marker():
    from listeners.commands import parse_btw, parse_command, parse_handoff

    assert parse_command("[!DONTFLAGTHIS] <@B1> !status", "B1") == "!status"
    assert parse_command("<@B1> [!DONTFLAGTHIS] !help", "B1") == "!help"
    assert parse_btw("[!DONTFLAGTHIS] <@B1> !btw what's running?", "B1") == "what's running?"
    assert parse_handoff("[!DONTFLAGTHIS] <@B1> !fork dm keep going", "B1") == ("fork", "dm", "keep going")
    assert parse_command("<@B1> what does !status do?", "B1") is None
