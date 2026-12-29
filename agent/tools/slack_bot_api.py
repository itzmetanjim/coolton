import os
import json
import requests

from agent.redact import redact, strip_secret_keys
from agent.slack_api_url import SLACK_API


def slack_api_call_as_bot(method: str, api_parameters: dict, on_success=None) -> str:
    """Make an arbitrary Slack API call as the BOT (not cooltonUser), with SLACK_BOT_TOKEN.

    on_success is called with the parsed response when the call succeeds. Returns a
    success/error message.
    """
    return slack_api_call_with_token("SLACK_BOT_TOKEN", method, api_parameters, on_success,
                                     context="slack_api_call_as_bot")


def slack_api_call_with_token(token_env: str, method: str, api_parameters: dict, on_success=None,
                              context: str = "slack_api_call") -> str:
    """POST a Slack API method with the token in env var `token_env`; secrets stripped and redacted."""
    token = os.environ.get(token_env)
    if not token:
        return f"Error: {token_env} not configured"

    url = f"{SLACK_API}/{method}"
    headers = {"Authorization": f"Bearer {token}"}
    form = {
        k: json.dumps(v) if isinstance(v, (dict, list)) else v
        for k, v in api_parameters.items()
    }

    try:
        response = requests.post(url, data=form, headers=headers, timeout=30)
        res_json = strip_secret_keys(response.json())

        if res_json.get("ok"):
            if on_success:
                on_success(res_json)
            return f"Success: {redact(str(res_json), context=context)}"

        from agent.slack_access import api_error_note
        return f"Slack API error: {redact(str(res_json), context=context)}{api_error_note(res_json)}"

    except Exception as e:
        return f"Error executing Slack API call: {redact(str(e), context=context)}"
