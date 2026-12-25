"""agent.user_timezone and the tools that use it: times in the requester's own zone."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import user_timezone


@pytest.fixture(autouse=True)
def fresh_cache():
    user_timezone._cache.clear()
    yield
    user_timezone._cache.clear()


def _client(tz):
    client = Mock()
    client.users_info.return_value = {"user": {"tz": tz}}
    return client


def test_the_profile_timezone_is_used_and_cached():
    client = _client("Asia/Dhaka")
    assert user_timezone.timezone_of("U1", client) == "Asia/Dhaka"
    assert user_timezone.timezone_of("U1", client) == "Asia/Dhaka"
    client.users_info.assert_called_once()


def test_an_unknown_zone_or_failed_lookup_is_empty():
    assert user_timezone.timezone_of("U1", _client("Mars/Olympus")) == ""
    broken = Mock()
    broken.users_info.side_effect = RuntimeError("ratelimited")
    assert user_timezone.timezone_of("U2", broken) == ""
    assert user_timezone.timezone_of("automated", _client("Asia/Dhaka")) == ""


def test_get_datetime_gives_the_requesters_local_time():
    from agent.agent import get_datetime

    ctx = SimpleNamespace(deps=SimpleNamespace(user_id="U1", on_behalf_of="", client=_client("Asia/Dhaka")))
    text = get_datetime(ctx)
    assert "UTC" in text and "Asia/Dhaka" in text and "UTC+06:00" in text


def test_a_scheduled_task_defaults_to_the_requesters_timezone(monkeypatch):
    from agent.agent import create_scheduled_task_tool

    seen = {}

    def fake_create(user_id, channel_id, thread_ts, prompt, cron, timezone, **options):
        seen["tz"] = timezone
        return "Created scheduled task abc"

    monkeypatch.setattr("agent.scheduler.create_scheduled_task", fake_create)
    deps = SimpleNamespace(user_id="U1", on_behalf_of="", channel_id="C1", thread_ts="1.1",
                           client=_client("America/New_York"))
    result = create_scheduled_task_tool(SimpleNamespace(deps=deps), "standup", "0 9 * * 1-5")
    assert seen["tz"] == "America/New_York" and "America/New_York" in result


def test_a_failed_lookup_is_not_cached_as_no_timezone():
    """One rate-limited users.info mustn't pin someone to UTC for six hours."""
    client = Mock()
    client.users_info.side_effect = [RuntimeError("ratelimited"), {"user": {"tz": "Asia/Dhaka"}}]
    assert user_timezone.timezone_of("U1", client) == ""
    assert user_timezone.timezone_of("U1", client) == "Asia/Dhaka"


def test_an_empty_profile_timezone_is_still_cached():
    client = _client("")
    assert user_timezone.timezone_of("U1", client) == ""
    assert user_timezone.timezone_of("U1", client) == ""
    client.users_info.assert_called_once()
