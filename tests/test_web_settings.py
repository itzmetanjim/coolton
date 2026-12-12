"""The web UI's settings API (web/settings.py): what the Slack App Home does, from the web.

Routes are called directly with require_slack_id patched, like
tests/test_web_conversation_routes.py, and every store points at a temp folder.
"""

from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from web import settings


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    from agent import byok_store, mcp_server_store, policy_consent
    from listeners.actions import instructions_actions

    monkeypatch.chdir(tmp_path)  # every store keeps its file in the working directory
    monkeypatch.setenv(byok_store.BYOK_ENV_KEY, "")
    monkeypatch.setattr(policy_consent, "_STORE_PATH", tmp_path / "policy_consents.json")
    monkeypatch.setattr(byok_store, "_resolve_host", lambda host: ["93.184.216.34"])  # a public address
    monkeypatch.setattr(mcp_server_store, "validate_endpoint_url", lambda url: url, raising=False)
    assert instructions_actions.INSTRUCTIONS_FILE == "custom_instructions.json"


def as_user(user_id):
    return patch.object(settings, "require_slack_id", return_value=user_id)


def req():
    return Mock()


def endpoint(**overrides):
    body = {"name": "Mine", "base_url": "https://api.example.com/v1", "api_key": "k-test", "model": "m-1"}
    body.update(overrides)
    return settings.EndpointBody(**body)


def test_signed_out_gets_401():
    with as_user(None), pytest.raises(HTTPException) as e:
        settings.get_settings(req())
    assert e.value.status_code == 401


def test_endpoints_belong_to_whoever_added_them():
    with as_user("U1"):
        ep_id = settings.add_endpoint(endpoint(), req())["id"]
        assert settings.get_settings(req())["text_endpoint_id"] == ep_id  # the first one becomes the default, like Slack
    with as_user("U2"):
        for call in (lambda: settings.delete_endpoint(ep_id, req()),
                     lambda: settings.edit_endpoint(ep_id, endpoint(name="x"), req()),
                     lambda: settings.set_default(settings.DefaultsBody(kind="image", endpoint_id=ep_id), req())):
            with pytest.raises(HTTPException) as e:
                call()
            assert e.value.status_code == 404
        assert settings.get_settings(req())["endpoints"] == []


def test_an_endpoint_needs_its_fields_and_a_key():
    with as_user("U1"):
        for bad in (endpoint(name=" "), endpoint(model=""), endpoint(api_key="")):
            with pytest.raises(HTTPException) as e:
                settings.add_endpoint(bad, req())
            assert e.value.status_code == 400


def test_a_private_address_is_refused_by_the_same_check_slack_uses(monkeypatch):
    from agent import byok_store

    monkeypatch.setattr(byok_store, "_resolve_host", lambda host: ["10.0.0.5"])
    with as_user("U1"), pytest.raises(HTTPException) as e:
        settings.add_endpoint(endpoint(), req())
    assert e.value.status_code == 400


def test_defaults_can_go_back_to_coolton_models():
    with as_user("U1"):
        ep_id = settings.add_endpoint(endpoint(), req())["id"]
        settings.set_default(settings.DefaultsBody(kind="image", endpoint_id=ep_id), req())
        settings.set_default(settings.DefaultsBody(kind="text", endpoint_id=None), req())
        state = settings.get_settings(req())
    assert state["image_endpoint_id"] == ep_id and state["text_endpoint_id"] is None


def test_instructions_are_saved_and_capped():
    with as_user("U1"):
        settings.set_instructions(settings.InstructionsBody(text="be brief"), req())
        assert settings.get_settings(req())["instructions"] == "be brief"
        with pytest.raises(HTTPException) as e:
            settings.set_instructions(settings.InstructionsBody(text="x" * (settings.MAX_INSTRUCTIONS + 1)), req())
    assert e.value.status_code == 400


def test_opting_in_and_out_from_the_web():
    from agent.policy_consent import has_consent

    with as_user("U1"):
        assert settings.set_policy(settings.PolicyBody(opt_in=True), req()) == {"consented": True, "joined_channel": False}
        assert has_consent("U1")
        settings.set_policy(settings.PolicyBody(opt_in=False), req())
    assert not has_consent("U1")


def test_opting_in_and_joining_invites_them_to_the_channel():
    client = Mock()
    with as_user("U1"), patch("slack_sdk.WebClient", return_value=client):
        result = settings.set_policy(settings.PolicyBody(opt_in=True, join_channel=True), req())
    from agent.policy_consent import POLICY_CHANNEL_ID

    client.conversations_invite.assert_called_once_with(channel=POLICY_CHANNEL_ID, users="U1")
    assert result["joined_channel"] is True


def test_provider_tests_are_for_admins_only():
    with as_user("UNOTADMIN"), pytest.raises(HTTPException) as e:
        settings.test_providers(settings.ProviderTestBody(), req())
    assert e.value.status_code == 403


def test_an_mcp_server_that_doesnt_answer_isnt_saved():
    with as_user("U1"), patch("agent.mcp_server_store.probe_server", return_value=(False, "refused", "auto")):
        with pytest.raises(HTTPException) as e:
            settings.add_mcp_server(settings.McpServerBody(name="n", url="https://mcp.example.com/mcp"), req())
        assert "wasn't saved" in e.value.detail
        assert settings.get_settings(req())["mcp_servers"] == []


def test_without_consent_the_web_asks_with_slacks_prompt(tmp_path, monkeypatch):
    from web import conversation_log as log
    from web import runner

    monkeypatch.setattr(log, "STORE_DIR", str(tmp_path / "web_conversations"))
    conversation_id = log.create_conversation("U1")
    with patch.object(runner._executor, "submit") as submit:
        runner.submit_message(conversation_id, "U1", "hi")
    submit.assert_not_called()
    events = log.read_events(conversation_id)
    prompt = next(e for e in events if e["type"] == "policy_prompt")
    assert "opt in to the [Coolton policy]" in prompt["text"] and prompt["url"].startswith("https://")
    assert events[-1]["type"] == "turn_end" and events[-1]["reason"] == "no policy consent"


def test_the_thinking_trace_setting_is_saved_per_person():
    with as_user("U1"):
        assert settings.get_settings(req())["trace_style"] == "detailed"
        settings.set_prefs(settings.PrefsBody(trace_style="compact"), req())
        assert settings.get_settings(req())["trace_style"] == "compact"
        with pytest.raises(HTTPException) as e:
            settings.set_prefs(settings.PrefsBody(trace_style="sparkly"), req())
        assert e.value.status_code == 400
    with as_user("U2"):
        assert settings.get_settings(req())["trace_style"] == "detailed"


def test_reminders_and_scheduled_tasks_are_managed_from_settings(monkeypatch):
    from agent import scheduler

    monkeypatch.setattr(scheduler, "_scheduler", None)
    scheduler.schedule_reminder("U1", "C1", "stretch", 600)
    scheduler.create_scheduled_task("U1", "C1", "", "post the standup", "0 9 * * 1-5", "UTC")
    with as_user("U1"):
        data = settings.get_settings(req())
        reminder_id = data["reminders"][0]["id"]
        task_id = data["scheduled_tasks"][0]["id"]
        settings.scheduled_task_route(task_id, "pause", req())
        assert settings.get_settings(req())["scheduled_tasks"][0]["paused"] is True
        with pytest.raises(HTTPException) as e:
            settings.scheduled_task_route(task_id, "explode", req())
        assert e.value.status_code == 404
    with as_user("U2"):  # someone else can't touch them
        for call in (lambda: settings.cancel_reminder_route(reminder_id, req()),
                     lambda: settings.delete_scheduled_task_route(task_id, req())):
            with pytest.raises(HTTPException) as e:
                call()
            assert e.value.status_code == 400
    with as_user("U1"):
        settings.cancel_reminder_route(reminder_id, req())
        settings.delete_scheduled_task_route(task_id, req())
        data = settings.get_settings(req())
        assert data["reminders"] == [] and data["scheduled_tasks"] == []
