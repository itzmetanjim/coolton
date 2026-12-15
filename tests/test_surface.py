"""agent.surface.get_surface + SlackSurface — the split between "talk about the
current conversation" and "talk to Slack itself" that lets a second transport
(the web UI) reuse every tool that isn't about the current thread unchanged.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.surface import get_surface
from agent.surfaces.slack import SlackSurface


def test_get_surface_builds_a_slack_surface_from_a_real_agent_deps():
    from agent.deps import AgentDeps

    client = Mock()
    deps = AgentDeps(client=client, user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.2")
    surface = get_surface(deps)
    assert isinstance(surface, SlackSurface)
    assert surface.client is client
    assert surface.channel_id == "C1"
    assert surface.thread_ts == "1.1"
    assert surface.message_ts == "1.2"


def test_get_surface_caches_on_the_deps_object():
    from agent.deps import AgentDeps

    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.2")
    first = get_surface(deps)
    second = get_surface(deps)
    assert first is second


def test_get_surface_returns_an_explicitly_set_surface_unchanged():
    from agent.deps import AgentDeps

    explicit = object()
    deps = AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts="1.1", message_ts="1.2", surface=explicit)
    assert get_surface(deps) is explicit


def test_get_surface_works_against_a_minimal_simplenamespace_deps():
    """A lot of the existing test suite (and every tool that predates the Surface
    split) builds `deps` as a bare SimpleNamespace, not a real AgentDeps — this
    must never require a `.get_surface()` method on deps itself."""
    deps = SimpleNamespace(client=Mock(), channel_id="C1", thread_ts="1.1")
    surface = get_surface(deps)
    assert isinstance(surface, SlackSurface)
    assert surface.message_ts == ""  # missing on the namespace, defaults gracefully
    assert surface.user_token is None


def test_slack_surface_post_text_sends_markdown_to_the_current_thread():
    client = Mock()
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    surface.post_text("hello **world**")
    client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts="1.1", markdown_text="hello **world**",
    )


def test_slack_surface_post_text_swallows_errors():
    client = Mock()
    client.chat_postMessage.side_effect = Exception("boom")
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    surface.post_text("hi")  # must not raise


def test_slack_surface_post_text_channel_level_posts_with_no_thread():
    """thread_ts="" is a code channel's channel-level conversation (see
    agent.code_channel_store) — it must post at channel level (thread_ts=None
    to Slack), not thread under a literal "" ts."""
    client = Mock()
    surface = SlackSurface(client, "C1", "", "1.2")
    surface.post_text("hello")
    client.chat_postMessage.assert_called_once_with(
        channel="C1", thread_ts=None, markdown_text="hello",
    )


def test_slack_surface_post_error_channel_level_posts_with_no_thread():
    client = Mock()
    surface = SlackSurface(client, "C1", "", "1.2")
    surface.post_error("oops")
    assert client.chat_postMessage.call_args.kwargs["thread_ts"] is None


def test_slack_surface_react_delegates_to_reactions_add():
    client = Mock()
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    result = surface.react("tada")
    client.reactions_add.assert_called_once_with(channel="C1", timestamp="1.2", name="tada")
    assert result == "Reacted with :tada:"


def test_slack_surface_react_treats_already_reacted_as_a_completed_call():
    """already_reacted isn't a real failure — the reaction is already there, which
    is the end state react() wants. Framing it as an error (like every other Slack
    API failure) reads as something to retry, and a model that takes "report tool
    errors, don't silently fall back" seriously will loop calling this again."""
    from slack_sdk.errors import SlackApiError

    client = Mock()
    client.reactions_add.side_effect = SlackApiError("already_reacted", {"error": "already_reacted"})
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    result = surface.react("tada")
    assert "Could not add reaction" not in result
    assert "already reacted" in result.lower()
    assert "tada" in result


def test_slack_surface_react_finds_slacks_name_for_an_emoji_or_falls_back_quietly():
    """Models use names Slack doesn't know: an emoji's Unicode name (light_bulb, where
    Slack says bulb) or one that doesn't exist (sulk). The reaction still happens, and the
    result never reads as an error (it shows in the plan block, and models pasted
    "Could not add reaction: invalid_name" into their replies)."""
    from slack_sdk.errors import SlackApiError

    known = {"bulb", "eyes", "tada"}

    def reactions_add(channel, timestamp, name):
        if name not in known:
            raise SlackApiError("invalid_name", {"error": "invalid_name"})

    client = Mock()
    client.reactions_add.side_effect = reactions_add
    surface = SlackSurface(client, "C1", "1.1", "1.2")

    assert surface.react(":light_bulb:") == "Reacted with :bulb: (Slack's name for :light_bulb:)."
    assert surface.react(":tada:") == "Reacted with :tada:"
    made_up = surface.react("sulk")
    assert made_up.startswith("Reacted with :eyes: instead") and "Could not" not in made_up
    assert [c.kwargs["name"] for c in client.reactions_add.call_args_list][-2:] == ["sulk", "eyes"]


def test_slack_surface_react_accepts_the_emoji_character_itself():
    client = Mock()
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    assert surface.react("🧮") == "Reacted with :abacus:"
    assert surface.react("👍🏽") == "Reacted with :thumbsup::skin-tone-4:"
    assert surface.react("+1::skin-tone-2") == "Reacted with :+1::skin-tone-2:"
    assert [c.kwargs["name"] for c in client.reactions_add.call_args_list] == [
        "abacus", "thumbsup::skin-tone-4", "+1::skin-tone-2"]


def test_slack_surface_react_still_reports_other_slack_errors():
    from slack_sdk.errors import SlackApiError

    client = Mock()
    client.reactions_add.side_effect = SlackApiError("channel_not_found", {"error": "channel_not_found"})
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    result = surface.react("tada")
    assert result == "Could not add reaction: channel_not_found"


def test_slack_surface_post_file_link_includes_thread_ts_when_present():
    client = Mock()
    client.chat_postMessage.return_value = {"ok": True}
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    result = surface.post_file_link("https://example.com/f", "report.csv")
    kwargs = client.chat_postMessage.call_args.kwargs
    assert kwargs["thread_ts"] == "1.1"
    assert "report.csv" in kwargs["text"]
    assert "Uploaded report.csv" in result


def test_slack_surface_post_file_link_reports_a_failed_post():
    client = Mock()
    client.chat_postMessage.return_value = {"ok": False, "error": "channel_not_found"}
    surface = SlackSurface(client, "C1", "1.1", "1.2")
    result = surface.post_file_link("https://example.com/f", "report.csv")
    assert "posting the link failed" in result


def test_slack_surface_set_engaged_delegates_to_leave_thread_store(monkeypatch):
    calls = []
    monkeypatch.setattr("agent.leave_thread_store.join_thread", lambda c, t: calls.append(("join", c, t)) or "joined")
    monkeypatch.setattr("agent.leave_thread_store.leave_thread", lambda c, t: calls.append(("leave", c, t)) or "left")
    surface = SlackSurface(Mock(), "C1", "1.1", "1.2")
    assert surface.set_engaged(True) == "joined"
    assert surface.set_engaged(False) == "left"
    assert calls == [("join", "C1", "1.1"), ("leave", "C1", "1.1")]


def test_slack_surface_stop_still_works_when_the_plan_message_failed_to_post(monkeypatch):
    """The hooks that honor !stop, steering and checkpoints used to be skipped
    along with the plan updates whenever there was no plan message."""
    import asyncio

    from agent.stop_store import HaltRun

    monkeypatch.setattr("agent.plan_block.stop_requested_for", lambda *a, **k: True)
    hooks = SlackSurface(Mock(), "C1", "1.1", "1.2").build_hooks(SimpleNamespace(plan_ts=None))
    deps = SimpleNamespace(plan_ts=None, channel_id="C1", thread_ts="1.1", run_started_at=0.0, plan_tasks={})
    before_tool = hooks._registry["before_tool_execute"][0].func
    call = SimpleNamespace(tool_name="fetch_url_tool", tool_call_id="abc")

    with pytest.raises(HaltRun):
        asyncio.run(before_tool(SimpleNamespace(deps=deps, messages=[]), call=call, tool_def=None, args={}))

