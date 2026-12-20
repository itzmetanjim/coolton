from agent import signing
from agent.tools import human_control


def handle_human_control_done(ack, body: dict, respond):
    ack()
    payload = signing.verify(human_control.DONE_PURPOSE, body["actions"][0].get("value", "")) or {}
    if not payload or payload.get("u") != (body.get("user") or {}).get("id"):
        return
    if human_control.done(payload.get("c", ""), payload.get("t", "")):
        text = "thanks! coolton is checking the page and will pick it back up."
    else:
        text = "that link has already ended, so there's nothing left to do here."
    respond(text=text, response_type="ephemeral", replace_original=False)
