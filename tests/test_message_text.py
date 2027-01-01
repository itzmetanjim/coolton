"""thread_context.message_text: forwards, bot cards and blocks reach the model."""

from thread_context.message_text import extra_text, full_text


def test_a_forward_with_no_comment_isnt_empty():
    msg = {"text": "", "attachments": [{
        "is_share": True, "is_msg_unfurl": True, "author_name": "Ava", "author_id": "U9",
        "channel_id": "C7", "text": "deploy is broken on main", "from_url": "https://x.slack.com/archives/C7/p1",
    }]}
    text = full_text(msg)
    assert "forwarded message from Ava (<@U9>) in <#C7>" in text
    assert "deploy is broken on main" in text and "https://x.slack.com/archives/C7/p1" in text


def test_a_forward_whose_words_are_only_in_blocks():
    msg = {"text": "look", "attachments": [{"is_share": True, "author_name": "Ava", "message_blocks": [
        {"message": {"blocks": [{"type": "rich_text", "elements": [
            {"type": "rich_text_section", "elements": [{"type": "text", "text": "ship it friday"}]}]}]}}]}]}
    assert "ship it friday" in extra_text(msg)


def test_a_github_card():
    msg = {"bot_id": "B1", "text": "", "attachments": [{
        "pretext": "New pull request", "title": "#42 Fix login", "title_link": "https://github.com/o/r/pull/42",
        "text": "Fixes the redirect loop", "fields": [{"title": "Status", "value": "open"}], "footer": "o/r",
    }]}
    text = full_text(msg)
    for piece in ("New pull request", "#42 Fix login", "https://github.com/o/r/pull/42", "Fixes the redirect loop",
                  "Status: open", "o/r"):
        assert piece in text


def test_a_bots_blocks_are_its_content():
    msg = {"bot_id": "B1", "text": "CI finished", "blocks": [
        {"type": "header", "text": {"type": "plain_text", "text": "Build failed"}},
        {"type": "section", "fields": [{"type": "mrkdwn", "text": "*Job:* test"}]},
        {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Rerun"}}]},
    ]}
    text = extra_text(msg)
    assert "Build failed" in text and "*Job:* test" in text and "[buttons: Rerun]" in text


def test_a_persons_rich_text_isnt_repeated():
    msg = {"user": "U1", "text": "hello there", "blocks": [{"type": "rich_text", "elements": [
        {"type": "rich_text_section", "elements": [{"type": "text", "text": "hello there"}]}]}]}
    assert extra_text(msg) == ""


def test_link_previews_are_kept_short():
    msg = {"text": "<https://example.com>", "attachments": [{
        "service_name": "Example", "title": "Example Domain", "text": "x" * 5000, "original_url": "https://example.com"}]}
    text = extra_text(msg)
    assert "Example Domain" in text and len(text) < 600


def test_thread_history_shows_a_forward():
    from thread_context.thread_history import _has_content, _to_model_message

    msg = {"user": "U1", "ts": "1.1", "text": "", "attachments": [{"is_share": True, "author_name": "Ava", "text": "the plan"}]}
    assert _has_content(msg)

    class Client:
        def users_info(self, user):
            return {"user": {"profile": {"display_name": "Bo"}}}

    message = _to_model_message(Client(), msg, {}, "")
    assert "the plan" in message.parts[0].content


def test_the_message_being_answered_names_its_attachments(monkeypatch):
    """Older thread messages already listed their files; the one being answered didn't,
    so coolton didn't know a non-image file was there to download."""
    from unittest.mock import Mock, patch

    from listeners.events.message import handle_message

    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
    monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)
    event = {"type": "message", "subtype": "file_share", "channel_type": "im", "text": "what's in this?",
             "ts": "5.0", "channel": "D1", "user": "U1",
             "files": [{"id": "F9", "name": "report.pdf", "mimetype": "application/pdf"}]}
    with patch("listeners.events.turn.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=False):
        handle_message(client=Mock(), context=Mock(channel_id="D1", user_id="U1", user_token=None), event=event,
                       logger=Mock(), say=Mock(), say_stream=Mock(), set_status=None)
    assert run_turn.call_args.kwargs["text"] == (
        "what's in this? [attachments: report.pdf (F9); not opened: download_attachments_to_sandbox "
        "or get_slack_file_tool]")
