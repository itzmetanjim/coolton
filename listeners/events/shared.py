"""What coolton's message and app_mention handlers both do before a turn."""

import importlib
import logging
import threading
import time

from agent.active_runs import atomically, is_run_active, mark_run_started
from agent.ban_store import apply_ban_command, is_authorized, parse_ban_command
from agent.code_channel_store import is_expected_origin_context
from agent.steering_store import queue_steering_message
from agent.stop_store import request_stop

logger = logging.getLogger(__name__)

# Hardcoded: never respond in this channel, no matter what. The agent doesn't even start.
IGNORED_CHANNEL_ID = "C06QV2T1P4G"

_private_hooks = None  # the module, False when this deployment has none, None until first use


def _load_private_hooks():
    """A deployment's own private_hooks.py next to app.py, or None. It's gitignored, so it's
    never in the repo, and everything that uses it does nothing without it."""
    global _private_hooks
    if _private_hooks is None:
        try:
            _private_hooks = importlib.import_module("private_hooks")
        except ModuleNotFoundError as e:
            if e.name != "private_hooks":
                logger.exception("private_hooks.py couldn't be loaded")
            _private_hooks = False
        except Exception:
            logger.exception("private_hooks.py couldn't be loaded")
            _private_hooks = False
    return _private_hooks or None


DONT_FLAG_MARKER = "[!DONTFLAGTHIS]"


def skips_private_hooks(event: dict) -> bool:
    """An admin's message containing [!DONTFLAGTHIS] (testing coolton, often through an MCP
    client) isn't given to private_hooks at all. Anyone else's marker does nothing, and so
    does one in a card button's label (card_click): anyone could have had coolton write it,
    and it would count as the admin's who clicks it."""
    from agent.admin_alerts import is_admin

    return (not event.get("card_click") and DONT_FLAG_MARKER.lower() in (event.get("text") or "").lower()
            and is_admin(event.get("user")))


def strip_dont_flag(text: str) -> str:
    """The text without the [!DONTFLAGTHIS] marker, so the model never sees it."""
    import re

    return re.sub(re.escape(DONT_FLAG_MARKER), "", text or "", flags=re.IGNORECASE).strip()


def pass_to_private_hooks(event: dict) -> None:
    """Give a message coolton is about to act on to private_hooks.on_message. It runs on its
    own thread: nothing it does or raises can slow down or change how the message is handled."""
    if skips_private_hooks(event):
        return
    hooks = _load_private_hooks()
    if not hooks or not hasattr(hooks, "on_message"):
        return

    def _run():
        try:
            hooks.on_message(event)
        except Exception:
            logger.exception("private_hooks.on_message failed")

    threading.Thread(target=_run, daemon=True, name="private-hooks").start()


def held_by_private_hooks(client, event: dict, channel_id: str, thread_ts: str) -> bool:
    """Whether private_hooks.hold_turn keeps this message from starting a turn (it then
    replies to the person itself). Asked only once a message would start a new turn, after
    !stop, commands and steering, so it can never stop or steer a run. If it's missing or
    fails, nothing is held: a broken hook must never stop coolton answering."""
    if skips_private_hooks(event):
        return False
    hooks = _load_private_hooks()
    if not hooks or not hasattr(hooks, "hold_turn"):
        return False
    try:
        return bool(hooks.hold_turn(client, event, channel_id, thread_ts))
    except Exception:
        logger.exception("private_hooks.hold_turn failed; answering as usual")
        return False


def register_private_hooks(app) -> None:
    """Let private_hooks.register add its own Slack listeners (buttons, modals)."""
    hooks = _load_private_hooks()
    if not hooks or not hasattr(hooks, "register"):
        return
    try:
        hooks.register(app)
    except Exception:
        logger.exception("private_hooks.register failed")


def _is_app_post(event: dict, user_id: str) -> bool:
    """Posted by a bot, or by an app with a user token (an app_id but no bot_id). An admin
    other than cooltonUser posting through an app (an MCP client testing coolton) counts
    as themselves; cooltonUser's own posts never do."""
    import os

    from agent.admin_alerts import is_admin

    if event.get("bot_id"):
        return True
    if not event.get("app_id"):
        return False
    user = event.get("user") or user_id
    return not is_admin(user) or user == os.environ.get("COOLTON_USER_ID", "")


def is_ignored(context, event: dict) -> bool:
    """Messages nothing in them can make coolton answer: in the ignored channel; from a bot
    or from an app posting with a user token (an app_id but no bot_id; cooltonUser's own
    posts too), unless an admin other than cooltonUser posted it; Slack's "Context from" opener in a code channel coolton made, which quotes
    the request the handoff turn already covers (agent.code_channel_store); Slack's post
    about a mention in a canvas (a document_mention, which coolton used to answer as if
    someone had asked her something); or from a banned user.

    A banned user gets nothing at all: not !stop and not a steer into someone else's
    active run, neither of which reaches run_agent_turn's own is_banned() check."""
    from agent.ban_store import is_banned

    return (
        context.channel_id == IGNORED_CHANNEL_ID
        or _is_app_post(event, context.user_id)
        or is_expected_origin_context(event.get("text", ""))
        or event.get("subtype") == "document_mention" or "document_mention" in event
        or is_banned(context.user_id)
    )


def _react_done(client, logger, channel_id: str, message_ts: str) -> None:
    try:
        client.reactions_add(channel=channel_id, timestamp=message_ts, name="white_check_mark")
    except Exception:
        logger.exception("Failed to react with a check mark")


def stop_thread(say, channel_id: str, thread_ts: str) -> None:
    """!stop: immediately halt every coolton run in this thread."""
    request_stop(channel_id, thread_ts)
    say(text="⏹️ stopping all your running coolton instances…", thread_ts=thread_ts)


def handled_ban_command(client, logger, text: str, bot_id: str, user_id: str, channel_id: str, message_ts: str) -> bool:
    """Apply a !ban / !unban, and say whether `text` was one. Silently ignored (not even a
    "not authorized" reply) for anyone but coolton's admins (admin_alerts.ADMIN_USER_IDS), so the mechanism
    isn't exposed to random users typing the syntax."""
    ban_command = parse_ban_command(text, bot_id)
    if not ban_command:
        return False
    if is_authorized(user_id):
        action, target_user_id, reason = ban_command
        apply_ban_command(client, action, target_user_id, reason)
        _react_done(client, logger, channel_id, message_ts)
    return True


def handled_threadrip_command(client, text: str, bot_id: str, user_id: str, channel_id: str,
                              event: dict) -> bool:
    """Run a `!threadrip [link]` (agent.thread_rip), and say whether `text` was one. Like
    !ban, only the admin's runs; anyone else's is dropped without a reply. Without a link
    it rips the thread the command was sent in."""
    import threading

    from agent.thread_rip import handle_threadrip, parse_threadrip

    is_command, link = parse_threadrip(text, bot_id)
    if not is_command:
        return False
    if is_authorized(user_id):
        threading.Thread(
            target=handle_threadrip, daemon=True, name="threadrip",
            args=(client, link, user_id, channel_id, event.get("thread_ts") or "", event.get("thread_ts")),
        ).start()
    return True


def steer_or_reserve(client, logger, channel_id: str, thread_ts: str, text: str, user_id: str,
                     message_ts: str) -> float | None:
    """coolton is already working in this thread: steer the run in flight instead of racing
    a second one alongside it (agent/steering_store.py, plan_block.after_tool), and return
    None. Otherwise reserve the thread for this message's turn in the same step, so a
    second message arriving meanwhile steers into it instead of starting its own, and
    return the reservation's start time: the caller passes it to run_agent_turn as
    `reserved_at`, and to turn.release_reservation when it's done, whatever happened."""
    reserved_at = time.time()
    with atomically():
        steered = is_run_active(channel_id, thread_ts)
        if steered:
            queue_steering_message(channel_id, thread_ts, text, user_id, message_ts)
        else:
            mark_run_started(channel_id, thread_ts, reserved_at)
    if not steered:
        return reserved_at
    logger.info(f"Steering: queuing message into active run {channel_id}/{thread_ts}: {text[:200]}")
    _react_done(client, logger, channel_id, message_ts)
    return None


def handle_btw(client, say, event: dict, channel_id: str, thread_ts: str, user_id: str, question: str, *,
               is_dm: bool, consented: bool = False) -> None:
    """A `!btw` side question (agent.btw): answered in the background, after the opt-in
    check (unless the caller already made it) and private_hooks.hold_turn, like a turn."""
    if not consented:
        from agent.policy_consent import ensure_consent

        if not ensure_consent(client, say, user_id=user_id, channel_id=channel_id, thread_ts=thread_ts,
                              message_ts=event["ts"]):
            return
    if held_by_private_hooks(client, event, channel_id, thread_ts):
        return
    from agent import btw

    btw.start(client, channel_id, thread_ts, user_id, question, is_dm=is_dm, in_thread=bool(event.get("thread_ts")))


def report_failure(say, logger, event: dict, e: Exception) -> None:
    """run_agent_turn reports its own errors in its plan block (turn.py); this covers a
    failure before or around that call, when no plan block was ever sent."""
    from agent import turn_errors

    logger.exception(f"Failed to handle message: {e}")
    turn_errors.report(e, event.get("channel", ""), event.get("thread_ts") or event.get("ts", ""))
    say(text=turn_errors.user_text(e), thread_ts=event.get("thread_ts") or event["ts"])
