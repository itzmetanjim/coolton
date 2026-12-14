"""The Start, Edit and Cancel buttons on a `!handoff`/`!fork` brief (agent.handoff), and
the Edit modal's submission."""
import logging
import threading

from slack_sdk import WebClient

from agent import handoff

logger = logging.getLogger(__name__)

_EXPIRED = "that brief expired (they last 30 minutes). run the command again for a new one."


def _clicked(body: dict) -> tuple[str, str]:
    return body["actions"][0].get("value", ""), (body.get("user") or {}).get("id", "")


def _own_pending(body: dict) -> handoff.Pending | None:
    """The brief the button is on, if it's still pending and the clicker asked for it."""
    pending_id, user_id = _clicked(body)
    pending = handoff.get(pending_id)
    if pending is None:
        handoff.respond_ephemeral(body.get("response_url", ""), {"replace_original": True, "text": _EXPIRED})
        return None
    if pending.requester_id != user_id:
        return None
    pending.response_url = body.get("response_url", "") or pending.response_url
    return pending


def handle_handoff_start(ack, body: dict, client: WebClient):
    ack()
    from agent.ban_store import is_banned

    pending_id, user_id = _clicked(body)
    pending = handoff.get(pending_id)
    if pending is None:
        handoff.respond_ephemeral(body.get("response_url", ""), {"replace_original": True, "text": _EXPIRED})
        return
    if pending.requester_id != user_id or is_banned(user_id):
        return
    # Taken, so a second click (or one racing this) can't start it twice.
    pending = handoff.take(pending_id)
    if pending is None:
        return
    response_url = body.get("response_url", "") or pending.response_url
    handoff.respond_ephemeral(response_url, {"replace_original": True, "text": "starting the new thread…"})

    def run():
        try:
            _, line = handoff.start(client, pending)
        except Exception:
            logger.exception("handoff: start failed")
            line = "something went wrong starting the new thread. run the command again."
        handoff.respond_ephemeral(response_url, {"replace_original": True, "text": line})

    threading.Thread(target=run, daemon=True, name="handoff-start").start()


def handle_handoff_edit(ack, body: dict, client: WebClient):
    ack()
    pending = _own_pending(body)
    if pending is None:
        return
    try:
        client.views_open(trigger_id=body["trigger_id"], view=handoff.edit_modal(pending))
    except Exception:
        logger.exception("handoff: couldn't open the edit modal")


def handle_handoff_cancel(ack, body: dict, client: WebClient):
    ack()
    pending = _own_pending(body)
    if pending is None:
        return
    handoff.take(pending.id)
    handoff.respond_ephemeral(pending.response_url, {"delete_original": True})


def handle_handoff_edit_submit(ack, body: dict, client: WebClient):
    view = body.get("view") or {}
    brief = (((view.get("state") or {}).get("values") or {}).get("brief", {}).get("value", {}).get("value") or "").strip()
    if not brief:
        ack(response_action="errors", errors={"brief": "the brief can't be empty"})
        return
    pending = handoff.get(view.get("private_metadata", ""))
    if pending is None:
        ack(response_action="errors", errors={"brief": "this brief expired or already started. run the command again."})
        return
    ack()
    if pending.requester_id != (body.get("user") or {}).get("id"):
        return
    pending.brief = handoff.clean_brief(brief[:handoff.EDIT_MAX_CHARS]) or pending.brief
    pending.edited = True
    handoff.respond_ephemeral(pending.response_url, {
        "replace_original": True, "text": f"{pending.kind} brief: {pending.brief[:200]}",
        "blocks": handoff.blocks(pending),
    })
