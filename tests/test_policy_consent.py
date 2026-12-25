import json

from agent import policy_consent as policy


def test_consent_roundtrip_and_revocation(tmp_path, monkeypatch):
    path = tmp_path / "consents.json"
    monkeypatch.setattr(policy, "_STORE_PATH", path)
    assert not policy.has_consent("U1")
    policy.record_consent("U1", joined_policy_channel=True)
    assert policy.has_consent("U1")
    assert json.loads(path.read_text())["consents"]["U1"]["joined_policy_channel"]
    policy.revoke_consent("U1")
    assert not policy.has_consent("U1")


def test_user_is_in_policy_channel_paginates_past_the_first_page():
    """conversations.members caps at 1000 per call; a channel with more members
    than that must not silently miss anyone past the first page."""
    from unittest.mock import Mock

    client = Mock()
    client.conversations_members.side_effect = [
        {"members": ["U_early"], "response_metadata": {"next_cursor": "page2"}},
        {"members": ["U_late"], "response_metadata": {"next_cursor": ""}},
    ]
    assert policy.user_is_in_policy_channel(client, "U_late")
    assert client.conversations_members.call_count == 2
    second_call_kwargs = client.conversations_members.call_args_list[1].kwargs
    assert second_call_kwargs["cursor"] == "page2"


def test_user_is_in_policy_channel_false_when_not_found_after_all_pages():
    from unittest.mock import Mock

    client = Mock()
    client.conversations_members.side_effect = [
        {"members": ["U_a"], "response_metadata": {"next_cursor": "page2"}},
        {"members": ["U_b"], "response_metadata": {"next_cursor": ""}},
    ]
    assert not policy.user_is_in_policy_channel(client, "U_absent")


def test_ensure_consent_skips_the_slack_api_call_when_already_recorded(tmp_path, monkeypatch):
    """ensure_consent runs on every single message; a user who already has
    consent recorded must not trigger a fresh conversations.members fetch every
    time — that's pure waste for the common case, and a real-time membership
    listener already keeps recorded consent in sync with channel membership."""
    from unittest.mock import Mock

    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    policy.record_consent("U1", joined_policy_channel=True)

    client = Mock()
    result = policy.ensure_consent(
        client, Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.1",
    )

    assert result is True
    client.conversations_members.assert_not_called()


def test_pending_request_is_single_use(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    pending_id = policy.save_pending({"user_id": "U1", "text": "hello"})
    assert policy.pop_pending(pending_id, "U2") is None  # someone else's click uses nothing up
    assert policy.pop_pending(pending_id, "U1")["text"] == "hello"
    assert policy.pop_pending(pending_id, "U1") is None


def test_a_person_is_prompted_once_in_a_while_and_old_prompts_are_forgotten(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    now = [1_000_000.0]
    monkeypatch.setattr(policy.time, "time", lambda: now[0])
    first = policy.save_pending({"user_id": "U1"})
    assert first and policy.save_pending({"user_id": "U1"}) is None
    assert policy.save_pending({"user_id": "U2"})
    now[0] += policy.PROMPT_EVERY_SECONDS + 1
    assert policy.save_pending({"user_id": "U1"})
    now[0] += policy.PENDING_TTL_SECONDS
    policy.save_pending({"user_id": "U3"})
    pending = json.loads((tmp_path / "consents.json").read_text())["pending"].values()
    assert [p["user_id"] for p in pending] == ["U3"]


def test_opting_out_sticks_while_still_in_the_policy_channel(tmp_path, monkeypatch):
    """Being in #coolton is consent, unless they opted out: only opting in again undoes that."""
    from unittest.mock import Mock

    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    client = Mock()
    client.conversations_members.return_value = {"members": ["U1"]}
    policy.record_consent("U1", joined_policy_channel=True)
    policy.revoke_consent("U1", opted_out=True)
    assert not policy.ensure_consent(client, Mock(), user_id="U1", channel_id="C1", thread_ts="1.1",
                                     message_ts="1.1")
    assert not policy.has_consent("U1")
    policy.record_consent("U1")
    policy.revoke_consent("U1")  # leaving the channel isn't opting out
    assert policy.user_is_in_policy_channel(client, "U1")


def test_policy_buttons_have_requested_labels():
    blocks = policy.build_opt_in_blocks("pending")
    buttons = blocks[1]["elements"]
    assert buttons[0]["text"]["text"] == "opt in and join channel"
    assert buttons[0]["style"] == "primary"
    assert buttons[1]["text"]["text"] == "opt in without joining channel"
    assert "style" not in buttons[1]


def test_leaving_policy_channel_revokes_consent(monkeypatch):
    from unittest.mock import Mock
    from listeners.events.policy_membership import handle_member_left_channel

    record = Mock()
    monkeypatch.setattr("listeners.events.policy_membership.revoke_consent", record)
    logger = Mock()
    handle_member_left_channel(Mock(), {"channel": policy.POLICY_CHANNEL_ID, "user": "U1"}, logger)
    record.assert_called_once_with("U1")


def test_leaving_other_channel_does_not_revoke(monkeypatch):
    from unittest.mock import Mock
    from listeners.events.policy_membership import handle_member_left_channel

    record = Mock()
    monkeypatch.setattr("listeners.events.policy_membership.revoke_consent", record)
    handle_member_left_channel(Mock(), {"channel": "COTHER", "user": "U1"}, Mock())
    record.assert_not_called()


def test_joining_policy_channel_records_consent(monkeypatch):
    from unittest.mock import Mock
    from listeners.events.policy_membership import handle_member_joined_channel

    record = Mock()
    monkeypatch.setattr("listeners.events.policy_membership.record_consent", record)
    logger = Mock()
    handle_member_joined_channel(Mock(), {"channel": policy.POLICY_CHANNEL_ID, "user": "U1"}, logger)
    record.assert_called_once_with("U1", joined_policy_channel=True)


def test_joining_other_channel_does_not_record_consent(monkeypatch):
    from unittest.mock import Mock
    from listeners.events.policy_membership import handle_member_joined_channel

    record = Mock()
    monkeypatch.setattr("listeners.events.policy_membership.record_consent", record)
    handle_member_joined_channel(Mock(), {"channel": "COTHER", "user": "U1"}, Mock())
    record.assert_not_called()


def test_clear_pending_for_user_only_removes_that_users_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    for user in ("U1", "U2"):
        policy.save_pending({"user_id": user, "text": "hello"})
    policy.clear_pending_for_user("U1")
    pending = json.loads((tmp_path / "consents.json").read_text())["pending"]
    assert pending
    assert all(p["user_id"] == "U2" for p in pending.values())


def test_opt_in_prompt_goes_to_a_dm_when_the_channel_is_read_only(tmp_path, monkeypatch):
    """Seen live: say() in a read-only channel raised restricted_action_read_only_channel
    and the whole message handler crashed, so the person never saw the prompt."""
    from unittest.mock import Mock

    from slack_sdk.errors import SlackApiError

    monkeypatch.setattr(policy, "_STORE_PATH", tmp_path / "consents.json")
    monkeypatch.setattr(policy, "user_is_in_policy_channel", lambda client, user_id: False)
    say = Mock(side_effect=SlackApiError("x", {"ok": False, "error": "restricted_action_read_only_channel"}))
    client = Mock()

    assert policy.ensure_consent(client, say, user_id="U9", channel_id="C1", thread_ts="1.1", message_ts="1.1") is False
    dm = client.chat_postMessage.call_args.kwargs
    assert dm["channel"] == "U9" and dm["blocks"][1]["elements"][0]["action_id"] == "policy_opt_in_join"


def test_user_is_in_policy_channel_reads_a_real_slack_response():
    """WebClient returns a SlackResponse, which isn't a dict: plain-dict mocks hid that
    membership never counted in production."""
    from unittest.mock import Mock

    from slack_sdk.web.slack_response import SlackResponse

    def _resp(data):
        return SlackResponse(client=Mock(), http_verb="POST",
                             api_url="https://slack.com/api/conversations.members",
                             req_args={}, data=data, headers={}, status_code=200)

    client = Mock()
    client.conversations_members.side_effect = [
        _resp({"ok": True, "members": ["U_a"], "response_metadata": {"next_cursor": "p2"}}),
        _resp({"ok": True, "members": ["U_member"], "response_metadata": {"next_cursor": ""}}),
    ]
    assert policy.user_is_in_policy_channel(client, "U_member")
