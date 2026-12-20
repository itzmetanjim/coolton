"""The web UI's settings: everything the Slack App Home lets you do
(listeners/views/app_home_builder.py), plus accepting the Coolton policy without
going to Slack.

Every route reuses the same stores and validation the App Home's action and modal
handlers use, so a change made here shows up in Slack and the other way round.
Writes are same-origin only (web.server's middleware) and always act on the
signed-in person's own data.
"""

from __future__ import annotations

import logging
import os
import threading

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from web.auth import require_slack_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/settings")

MAX_INSTRUCTIONS = 3000  # the App Home modal's max_length


def _user(request: Request) -> str:
    user_id = require_slack_id(request)
    if not user_id:
        raise HTTPException(401, "Not signed in")
    return user_id


def _bad(e: Exception) -> HTTPException:
    return HTTPException(400, str(e) or type(e).__name__)


def _slack_mcp_status() -> dict:
    """Same rule as listeners/events/app_home_opened.py: connected when there's a user
    token, else a link to install the Slack MCP server when OAuth is set up."""
    if not (os.environ.get("SLACK_CLIENT_ID") or os.environ.get("SLACK_USER_TOKEN")):
        return {"connected": False, "install_url": None}
    if os.environ.get("SLACK_USER_TOKEN"):
        return {"connected": True, "install_url": None}
    from urllib.parse import urljoin

    return {"connected": False, "install_url": urljoin(os.environ.get("SLACK_REDIRECT_URI", ""), "/slack/install")}


@router.get("")
def get_settings(request: Request):
    user_id = _user(request)
    from agent.admin_alerts import is_admin
    from agent.byok_store import get_image_endpoint_id, get_text_endpoint_id, get_user_endpoints
    from agent.mcp_server_store import get_user_servers
    from agent.policy_consent import POLICY_URL, has_consent
    from agent.scheduler import user_reminders, user_tasks
    from agent.triggers import user_triggers
    from agent.version import COMMIT_SHORT_HASH, COMMIT_URL
    from agent.user_prefs import tips_enabled, trace_style
    from agent.usage_budget import summary as usage_summary
    from listeners.actions.instructions_actions import get_user_instructions

    reminders = user_reminders(user_id)
    admin = is_admin(user_id)
    providers = []
    if admin:
        from agent import provider_config

        providers = [{"name": name, "model": config.get("model", "?")}
                     for name, config in provider_config.build_provider_order(user_id)]
    return {
        "policy": {"consented": has_consent(user_id), "url": POLICY_URL},
        "endpoints": get_user_endpoints(user_id),
        "text_endpoint_id": get_text_endpoint_id(user_id),
        "image_endpoint_id": get_image_endpoint_id(user_id),
        "instructions": get_user_instructions(user_id),
        "instructions_max": MAX_INSTRUCTIONS,
        "reminders": reminders,
        "scheduled_tasks": user_tasks(user_id),
        "triggers": user_triggers(user_id),
        "slack_mcp": _slack_mcp_status(),
        "mcp_servers": [{k: s.get(k) for k in ("id", "name", "url", "transport")} for s in get_user_servers(user_id)],
        "is_admin": admin,
        "trace_style": trace_style(user_id),
        "tips": tips_enabled(user_id),
        "guide_url": _guide_url(),
        "usage": usage_summary(user_id),
        "providers": providers,
        "commit": {"hash": COMMIT_SHORT_HASH, "url": COMMIT_URL},
    }


# --- policy ------------------------------------------------------------------------------

class PolicyBody(BaseModel):
    opt_in: bool
    join_channel: bool = False


@router.post("/policy")
def set_policy(body: PolicyBody, request: Request):
    """Opt in (optionally joining #coolton, like Slack's "opt in and join channel"
    button) or opt out (like the App Home's button)."""
    user_id = _user(request)
    from agent.policy_consent import POLICY_CHANNEL_ID, clear_pending_for_user, record_consent, revoke_consent

    if not body.opt_in:
        revoke_consent(user_id, opted_out=True)
        return {"consented": False}
    joined = False
    if body.join_channel:
        try:
            from slack_sdk import WebClient

            WebClient(token=os.environ.get("SLACK_BOT_TOKEN", "")).conversations_invite(
                channel=POLICY_CHANNEL_ID, users=user_id)
            joined = True
        except Exception as e:
            data = getattr(getattr(e, "response", None), "data", None) or {}
            joined = data.get("error") == "already_in_channel"
            if not joined:
                logger.warning("web opt-in: couldn't invite %s to the policy channel: %s", user_id, e)
    record_consent(user_id, joined_policy_channel=joined)
    clear_pending_for_user(user_id)
    return {"consented": True, "joined_channel": joined}


# --- BYOK endpoints ----------------------------------------------------------------------

class EndpointBody(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: str = ""


def _required(body: EndpointBody) -> None:
    for field_name in ("name", "base_url", "model"):
        if not getattr(body, field_name).strip():
            raise HTTPException(400, f"{field_name.replace('_', ' ')} is required")


def _owned_endpoint(user_id: str, ep_id: str) -> None:
    from agent.byok_store import get_user_endpoints

    if not any(ep["id"] == ep_id for ep in get_user_endpoints(user_id)):
        raise HTTPException(404, "No such endpoint")


@router.post("/endpoints")
def add_endpoint(body: EndpointBody, request: Request):
    user_id = _user(request)
    from agent.byok_store import add_endpoint as store_add

    _required(body)
    if not body.api_key.strip():
        raise HTTPException(400, "An API key is required")
    try:
        ep_id = store_add(user_id, body.name.strip(), body.base_url.strip(), body.api_key.strip(), body.model.strip())
    except Exception as e:
        raise _bad(e) from e
    return {"id": ep_id}


@router.patch("/endpoints/{ep_id}")
def edit_endpoint(ep_id: str, body: EndpointBody, request: Request):
    user_id = _user(request)
    _owned_endpoint(user_id, ep_id)
    _required(body)
    from agent.byok_store import update_endpoint

    try:
        update_endpoint(user_id, ep_id, body.name.strip(), body.base_url.strip(), body.api_key.strip(), body.model.strip())
    except Exception as e:
        raise _bad(e) from e
    return {"ok": True}


@router.delete("/endpoints/{ep_id}")
def delete_endpoint(ep_id: str, request: Request):
    user_id = _user(request)
    _owned_endpoint(user_id, ep_id)
    from agent.byok_store import delete_endpoint as store_delete

    store_delete(user_id, ep_id)
    return {"ok": True}


class DefaultsBody(BaseModel):
    kind: str  # "text" or "image"
    endpoint_id: str | None = None  # None: the global chain (text) / image generation off (image)


@router.put("/defaults")
def set_default(body: DefaultsBody, request: Request):
    user_id = _user(request)
    from agent.byok_store import set_image_endpoint, set_text_endpoint

    if body.kind not in ("text", "image"):
        raise HTTPException(400, 'kind must be "text" or "image"')
    if body.endpoint_id:
        _owned_endpoint(user_id, body.endpoint_id)
    (set_text_endpoint if body.kind == "text" else set_image_endpoint)(user_id, body.endpoint_id or None)
    return {"ok": True}


# --- custom instructions -------------------------------------------------------------------

class InstructionsBody(BaseModel):
    text: str = ""


@router.put("/instructions")
def set_instructions(body: InstructionsBody, request: Request):
    user_id = _user(request)
    if len(body.text) > MAX_INSTRUCTIONS:
        raise HTTPException(400, f"Instructions can be at most {MAX_INSTRUCTIONS} characters")
    from listeners.actions.instructions_actions import set_user_instructions

    set_user_instructions(user_id, body.text)
    return {"ok": True}


# --- display preferences ------------------------------------------------------------------

class PrefsBody(BaseModel):
    """Only the fields sent change."""
    trace_style: str | None = None
    tips: bool | None = None  # the usage tip under Slack replies (agent.usage_tips)


@router.put("/prefs")
def set_prefs(body: PrefsBody, request: Request):
    user_id = _user(request)
    from agent.user_prefs import set_pref

    try:
        if body.trace_style is not None:
            set_pref(user_id, "trace_style", body.trace_style)
        if body.tips is not None:
            set_pref(user_id, "tips", "on" if body.tips else "off")
    except ValueError as e:
        raise _bad(e)
    return {"ok": True}


def _guide_url() -> str:
    try:
        from agent.feature_guide_canvas import canvas_url

        return canvas_url()
    except Exception:
        logger.exception("Couldn't read the feature guide canvas link")
        return ""


# --- MCP servers -----------------------------------------------------------------------------

class McpServerBody(BaseModel):
    name: str
    url: str
    token: str = ""
    transport: str = "auto"
    headers: str = ""  # one "Name: value" per line, like the App Home modal


@router.post("/mcp-servers")
def add_mcp_server(body: McpServerBody, request: Request):
    """Same as the App Home modal: connect first, and only save a server that answers."""
    user_id = _user(request)
    from agent.mcp_server_store import add_server, parse_headers, probe_server

    try:
        headers = parse_headers(body.headers)
        ok, detail, transport = probe_server(body.url.strip(), body.token.strip(), body.transport or "auto", headers)
        if not ok:
            raise HTTPException(400, f"Couldn't connect to that MCP server, so it wasn't saved: {detail}")
        server_id = add_server(user_id, body.name, body.url.strip(), body.token.strip(), transport, headers)
    except HTTPException:
        raise
    except Exception as e:
        raise _bad(e) from e
    return {"id": server_id, "detail": detail}


@router.delete("/mcp-servers/{server_id}")
def delete_mcp_server(server_id: str, request: Request):
    user_id = _user(request)
    from agent.mcp_server_store import delete_server

    delete_server(user_id, server_id)
    return {"ok": True}


# --- fallback cache and provider tests -------------------------------------------------------

@router.delete("/reminders/{reminder_id}")
def cancel_reminder_route(reminder_id: str, request: Request):
    from agent.scheduler import cancel_reminder

    return _schedule_result(cancel_reminder(_user(request), reminder_id))


@router.delete("/triggers/{trigger_id}")
def cancel_trigger_route(trigger_id: str, request: Request):
    from agent.triggers import cancel

    return _schedule_result(cancel(_user(request), trigger_id))


@router.post("/scheduled-tasks/{task_id}/{action}")
def scheduled_task_route(task_id: str, action: str, request: Request):
    from agent import scheduler

    do = {"pause": scheduler.pause_scheduled_task, "resume": scheduler.resume_scheduled_task,
          "run": scheduler.run_scheduled_task_now}.get(action)
    if do is None:
        raise HTTPException(404, "Unknown action")
    return _schedule_result(do(_user(request), task_id))


@router.delete("/scheduled-tasks/{task_id}")
def delete_scheduled_task_route(task_id: str, request: Request):
    from agent.scheduler import delete_scheduled_task

    return _schedule_result(delete_scheduled_task(_user(request), task_id))


def _schedule_result(result: str) -> dict:
    """agent.scheduler's management functions answer in words, an "Error: ..." on failure."""
    if result.startswith("Error"):
        raise HTTPException(400, result.removeprefix("Error: "))
    return {"ok": True, "message": result}


@router.post("/fallback-cache/clear")
def clear_fallback_cache(request: Request):
    """Admin only: it's global, and the re-probe makes a real model call to every provider."""
    from agent.admin_alerts import is_admin

    if not is_admin(_user(request)):
        raise HTTPException(403, "Only the coolton maintainer can clear the fallback cache.")
    from agent.fallback_cache import clear_cache
    from listeners.actions.fallback_cache_actions import _refresh_now

    clear_cache()
    threading.Thread(target=_refresh_now, name="fallback-cache-manual-refresh", daemon=True).start()
    return {"ok": True}


class ProviderTestBody(BaseModel):
    provider: str = ""  # empty: every provider


@router.post("/providers/test")
def test_providers(body: ProviderTestBody, request: Request):
    """Admin only (real model calls, like the App Home's buttons). Waits for the results."""
    user_id = _user(request)
    from agent.admin_alerts import is_admin

    if not is_admin(user_id):
        raise HTTPException(403, "Only the coolton maintainer can run provider tests.")
    from agent import provider_config
    from agent.provider_probe import probe_all
    from listeners.actions.test_providers import _update_fallback_cache

    order = provider_config.build_provider_order(user_id)
    if body.provider:
        order = [entry for entry in order if entry[0] == body.provider]
        if not order:
            raise HTTPException(404, "No such provider")
    results = probe_all(order)
    _update_fallback_cache(results, full_sweep=not body.provider)
    return {"results": [
        {"provider": name, "ok": ok, "display": display, "seconds": round(elapsed, 1), "detail": detail}
        for name, ok, display, elapsed, detail in results
    ]}
