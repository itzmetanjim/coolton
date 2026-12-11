"""agent.turn_errors: what people read when a turn fails (never the raw provider errors)."""

from unittest.mock import patch

from pydantic_ai.exceptions import UsageLimitExceeded

from agent import turn_errors

ALL_FAILED = ("All AI providers failed.\n  - inception: raw HTTP 429 body: '{\"error\": \"Rate limit reached\"}'"
              " | status_code: 429, model_name: mercury-3")


def test_every_provider_failing_is_one_plain_line():
    text = turn_errors.user_text(RuntimeError(ALL_FAILED))
    assert "rate-limited" in text and "try again in a few minutes" in text
    assert "inception" not in text and "429" not in text and "raw HTTP" not in text


def test_out_of_credits_says_so():
    text = turn_errors.user_text(RuntimeError("All AI providers failed.\n  - hcai_0: status_code: 402 Insufficient credits"))
    assert "out of credits" in text


def test_the_step_limit_says_continue_works():
    text = turn_errors.user_text(UsageLimitExceeded("The next request would exceed the request_limit of 120"))
    assert "continue" in text


def test_the_admin_gets_the_details_once_per_kind():
    with patch("agent.admin_alerts.notify_admin") as notify:
        turn_errors.report(RuntimeError(ALL_FAILED), "C1", "1.1")
    assert "mercury-3" in notify.call_args.args[0]
    assert notify.call_args.kwargs["dedupe_key"] == "turn_error:all_failed"


def test_the_step_limit_isnt_reported_as_a_fault():
    with patch("agent.admin_alerts.notify_admin") as notify:
        turn_errors.report(UsageLimitExceeded("limit"), "C1", "1.1")
    notify.assert_not_called()
