"""The buttons and modal of a credentials request (agent.credentials_request)."""
import logging

from agent import credentials_request as creds

logger = logging.getLogger(__name__)

_ENDED = "This credentials request has already ended (answered, timed out, or coolton restarted)."


def _clicker(body: dict) -> str:
    return (body.get("user") or {}).get("id", "")


def handle_credentials_open(ack, body: dict, client, respond):
    ack()
    request = creds.check_token(body["actions"][0].get("value", ""), _clicker(body))
    if request is None:
        respond(text=_ENDED, response_type="ephemeral", replace_original=False)
        return
    creds.set_response_url(request["id"], body.get("response_url", ""))
    try:
        client.views_open(trigger_id=body["trigger_id"], view=creds.modal(request["id"]))
    except Exception:
        logger.exception("Couldn't open the credentials modal")
        respond(text="Couldn't open the form; click the button again.", response_type="ephemeral",
                replace_original=False)


def handle_credentials_decline(ack, body: dict, respond):
    ack()
    request = creds.check_token(body["actions"][0].get("value", ""), _clicker(body))
    if request is None:
        respond(text=_ENDED, response_type="ephemeral", replace_original=False)
        return
    creds.decline(request["id"])
    creds.update_prompt(body.get("response_url", ""), "You declined coolton's credentials request.")


def handle_credentials_submit(ack, body: dict, view: dict):
    request = creds.check_token(view.get("private_metadata", ""), _clicker(body))
    if request is None:
        names = _names_in(view)
        if names:
            ack(response_action="errors", errors={f"cred_{names[0]}": _ENDED[:150]})
        else:
            ack()
        return
    # Slack wants the modal acknowledged within 3 seconds, and waking the sandbox can take
    # longer: close it now and report a failure on the prompt, which stays open to retry.
    ack()
    values = creds.values_from_view(view, request["credentials"])
    error = creds.submit(request["id"], values)
    if error:
        creds.update_prompt(request.get("response_url", ""),
                            creds.prompt_text(request["id"]) + f"\n:warning: Not saved: {error}.",
                            blocks=creds.prompt_blocks(request["id"]) + [{"type": "context", "elements": [
                                {"type": "mrkdwn", "text": f":warning: Not saved: {error}."}]}])
        return
    given = [name for name, _ in request["credentials"] if name in values]
    text = (f"Saved {', '.join(f'`{n}`' for n in given)} for coolton." if given
            else "You declined coolton's credentials request.")
    creds.update_prompt(request.get("response_url", ""), text)


def _names_in(view: dict) -> list[str]:
    return [b["block_id"][len("cred_"):] for b in view.get("blocks") or []
            if str(b.get("block_id", "")).startswith("cred_")]
