"""Message shortcuts: "Ask coolton about this", "Explain with coolton" and "Translate with
coolton" in a message's ⋮ menu (manifest.json features.shortcuts).

Ask opens a modal with the message quoted, a question box and where to answer: in the
message's thread (a visible post saying who asked, then a turn like an @mention) or in
the person's DM with coolton. Explain and Translate always answer in that DM, so nothing
shows up in someone else's conversation, and they work in channels coolton isn't in.

Each goes through what an @mention does: bans, the ignored channel, asides (`##`, `;;`),
policy consent, private_hooks' hold, and RFC 2i tags (agent.rfc_tags). `no-agents-as-members`
refuses everything. Taking a message into a DM moves its content out of its conversation,
so `no-agent-reads` refuses that (rfc_tags.read_error with nothing as the current
conversation); answering in the message's own thread is allowed unless the channel also
has `no-agent-thread-subscriptions`. A DM answer only gets the rest of the thread as
context when that channel could be read from the DM anyway (slack_access.channel_read_error:
public and untagged). Refusals go to the person's DM, never to the channel.
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass

from slack_bolt import Say, SayStream

from agent import rfc_tags
from agent.mentions import defuse_mass_mentions

logger = logging.getLogger(__name__)

ASK = "ask_coolton_message"
EXPLAIN = "explain_message"
TRANSLATE = "translate_message"
ASK_SUBMIT = "ask_coolton_submit"

MODAL_QUOTE_LIMIT = 500
PROMPT_QUOTE_LIMIT = 4000
THREAD_CONTEXT_LIMIT = 20
_METADATA_LIMIT = 3000  # Slack's cap on a view's private_metadata


@dataclass
class Target:
    """The message a shortcut was used on."""
    channel_id: str
    ts: str
    thread_ts: str  # its thread (its own ts when it isn't a reply)
    author: str
    text: str
    has_thread: bool = False
    team_domain: str = ""


def target_from(body: dict) -> Target:
    from thread_context.message_text import full_text

    message = body.get("message") or {}
    ts = message.get("ts") or body.get("message_ts") or ""
    return Target(
        channel_id=(body.get("channel") or {}).get("id") or "",
        ts=ts,
        thread_ts=message.get("thread_ts") or ts,
        author=message.get("user") or message.get("bot_id") or "",
        text=full_text(message),
        has_thread=bool(message.get("thread_ts") or message.get("reply_count")),
        team_domain=(body.get("team") or {}).get("domain") or "",
    )


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _quote(text: str, limit: int) -> str:
    """`text` as a Slack quote that pings nobody."""
    clipped = defuse_mass_mentions(_clip(text, limit)) or "(no text)"
    return "\n".join(f"> {line}" for line in clipped.splitlines())


def _who(target: Target) -> str:
    return f"<@{target.author}>" if target.author.startswith(("U", "W")) else "someone"


def refusal(user_id: str, target: Target) -> str | None:
    """Why coolton won't touch this message for this person at all, or None."""
    from agent.ban_store import is_banned
    from listeners.events.shared import IGNORED_CHANNEL_ID

    if is_banned(user_id):
        return "you're banned from using coolton."
    if target.channel_id == IGNORED_CHANNEL_ID:
        return "coolton doesn't work in that channel."
    if rfc_tags.ignored_text(target.text):
        return "that message starts with `##`, `;;` or `aside ##`, so coolton doesn't read it."
    member = rfc_tags.member_error(target.channel_id)
    if member:
        return member + "."
    return None


def dm_error(target: Target) -> str | None:
    """Why the message can't be taken into the person's DM, or None (RFC 2i no-agent-reads)."""
    reason = rfc_tags.read_error(target.channel_id)
    if reason:
        return reason + ". Ask in the message's thread instead."
    return None


def thread_error(target: Target) -> str | None:
    """Why coolton can't answer about the message in its own thread, or None."""
    return rfc_tags.read_error(target.channel_id, target.channel_id, target.thread_ts, target.thread_ts)


def _dm_channel(client, user_id: str) -> str:
    return client.conversations_open(users=user_id)["channel"]["id"]


def _tell(client, user_id: str, text: str) -> None:
    """A note to the person in their DM with coolton (never in the source channel)."""
    try:
        client.chat_postMessage(channel=_dm_channel(client, user_id), text=text)
    except Exception:
        logger.exception("shortcuts: couldn't DM %s", user_id)


def _permalink(client, target: Target) -> str:
    try:
        return client.chat_getPermalink(channel=target.channel_id, message_ts=target.ts)["permalink"]
    except Exception:
        if not target.team_domain:
            return ""
        link = f"https://{target.team_domain}.slack.com/archives/{target.channel_id}/p{target.ts.replace('.', '')}"
        if target.thread_ts != target.ts:
            link += f"?thread_ts={target.thread_ts}&cid={target.channel_id}"
        return link


def _this_message(permalink: str) -> str:
    return f"<{permalink}|this message>" if permalink else "this message"


def _source(target: Target) -> str:
    where = "" if target.channel_id.startswith("D") else f" in <#{target.channel_id}>"
    return f"by {_who(target)}{where}"


def _run_turn(client, context, user_id: str, team_id: str, channel_id: str, thread_ts: str,
              message_ts: str, text: str, history) -> None:
    """Start a turn the way an @mention does, unless private_hooks holds it."""
    from listeners.events.shared import held_by_private_hooks, pass_to_private_hooks
    from listeners.events.turn import run_agent_turn

    event = {"type": "message", "channel": channel_id, "user": user_id, "text": text,
             "ts": message_ts, "thread_ts": thread_ts}
    pass_to_private_hooks(event)
    if held_by_private_hooks(client, event, channel_id, thread_ts):
        return
    run_agent_turn(
        client=client, logger=logger, channel_id=channel_id, thread_ts=thread_ts,
        message_ts=message_ts, user_id=user_id, user_token=getattr(context, "user_token", None),
        text=text, history=history,
        say=Say(client=client, channel=channel_id, thread_ts=thread_ts),
        say_stream=SayStream(client=client, channel=channel_id, thread_ts=thread_ts,
                             recipient_team_id=team_id or None, recipient_user_id=user_id),
    )


def _consented(client, user_id: str, dm: str, target: Target) -> bool:
    from agent.policy_consent import ensure_consent

    # No thread in the DM: opting in then just confirms there (policy_actions).
    return ensure_consent(client, Say(client=client, channel=dm), user_id=user_id, channel_id=dm,
                          thread_ts=None, message_ts=target.ts)


# --- the shortcuts ---------------------------------------------------------------------

def handle_message_shortcut(ack, body: dict, client, context, logger=logger):
    ack()
    user_id = (body.get("user") or {}).get("id") or ""
    target = target_from(body)
    callback = body.get("callback_id")
    try:
        refused = refusal(user_id, target)
        if refused:
            _tell(client, user_id, refused)
            return
        if callback == ASK:
            _open_ask_modal(client, body, user_id, target)
            return
        dm = _dm_channel(client, user_id)
        if not _consented(client, user_id, dm, target):
            return
        refused = dm_error(target)
        if refused:
            client.chat_postMessage(channel=dm, text=refused)
            return
        _explain_or_translate(client, context, body, user_id, dm, target, callback)
    except Exception:
        logger.exception("shortcuts: %s failed", callback)
        _tell(client, user_id, ":warning: something went wrong with that shortcut, try again.")


def _open_ask_modal(client, body: dict, user_id: str, target: Target) -> None:
    from agent.policy_consent import has_consent

    # The trigger_id lasts 3 seconds: open the modal first when consent is already on file,
    # and only go through the (slower) opt-in check otherwise.
    if not has_consent(user_id):
        dm = _dm_channel(client, user_id)
        if not _consented(client, user_id, dm, target):
            return
    try:
        client.views_open(trigger_id=body["trigger_id"], view=build_ask_modal(target))
    except Exception:
        logger.exception("shortcuts: couldn't open the ask modal")
        _tell(client, user_id, "couldn't open the question box in time, try the shortcut again.")


def build_ask_modal(target: Target) -> dict:
    return {
        "type": "modal",
        "callback_id": ASK_SUBMIT,
        "private_metadata": encode_target(target),
        "title": {"type": "plain_text", "text": "Ask coolton"},
        "submit": {"type": "plain_text", "text": "Ask"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn",
                                         "text": f"{_source(target)}:\n{_quote(target.text, MODAL_QUOTE_LIMIT)}"}},
            {"type": "input", "block_id": "prompt", "label": {"type": "plain_text", "text": "Your question"},
             "element": {"type": "plain_text_input", "action_id": "value", "multiline": True, "max_length": 3000,
                         "placeholder": {"type": "plain_text", "text": "What does this mean? Is it right?"}}},
            {"type": "input", "block_id": "where", "label": {"type": "plain_text", "text": "Answer"},
             "element": {"type": "radio_buttons", "action_id": "value",
                         "initial_option": _WHERE_OPTIONS[0], "options": _WHERE_OPTIONS}},
        ],
    }


_WHERE_OPTIONS = [
    {"text": {"type": "plain_text", "text": "In a DM, just to me"}, "value": "dm"},
    {"text": {"type": "plain_text", "text": "In the message's thread, for everyone"}, "value": "thread"},
]


def encode_target(target: Target) -> str:
    """The target as private_metadata, its text cut down until it fits Slack's limit."""
    data = asdict(target)
    limit = PROMPT_QUOTE_LIMIT
    while True:
        data["text"] = _clip(target.text, limit)
        encoded = json.dumps(data, ensure_ascii=False)
        if len(encoded) <= _METADATA_LIMIT or limit <= 0:
            return encoded
        limit -= max(100, len(encoded) - _METADATA_LIMIT)


def decode_target(metadata: str) -> Target:
    return Target(**json.loads(metadata))


def handle_ask_submit(ack, body: dict, client, context, logger=logger):
    user_id = (body.get("user") or {}).get("id") or ""
    view = body.get("view") or {}
    values = (view.get("state") or {}).get("values") or {}
    prompt = (((values.get("prompt") or {}).get("value") or {}).get("value") or "").strip()
    where = ((((values.get("where") or {}).get("value") or {}).get("selected_option") or {}).get("value")) or "dm"
    target = decode_target(view.get("private_metadata") or "{}")

    refused = refusal(user_id, target)
    if refused:
        ack(response_action="errors", errors={"prompt": refused})
        return
    refused = dm_error(target) if where == "dm" else thread_error(target)
    if refused:
        ack(response_action="errors", errors={"where": refused})
        return
    ack()
    team_id = (body.get("user") or {}).get("team_id") or (body.get("team") or {}).get("id") or ""
    try:
        if where == "thread":
            _ask_in_thread(client, context, user_id, team_id, target, prompt)
        else:
            _ask_in_dm(client, context, user_id, team_id, target, prompt)
    except Exception:
        logger.exception("shortcuts: answering an ask failed")
        _tell(client, user_id, ":warning: something went wrong answering that, try again.")


def _ask_text(user_id: str, target: Target, permalink: str, prompt: str) -> str:
    return (f"[<@{user_id}> used the \"Ask coolton about this\" shortcut on {_this_message(permalink)} "
            f"{_source(target)}.]\n{_quote(target.text, PROMPT_QUOTE_LIMIT)}\n\nTheir question: {prompt}")


def _ask_in_thread(client, context, user_id: str, team_id: str, target: Target, prompt: str) -> None:
    """A visible post in the message's thread saying who asked, then a turn there."""
    from listeners.events.shared import steered_into_active_run
    from thread_context import conversation_store

    permalink = _permalink(client, target)
    try:
        posted = client.chat_postMessage(
            channel=target.channel_id, thread_ts=target.thread_ts,
            text=f"<@{user_id}> asked coolton about {_this_message(permalink)}:\n{_quote(prompt, 3000)}",
        )
    except Exception as e:
        logger.info("shortcuts: couldn't post in %s (%s)", target.channel_id, e)
        _tell(client, user_id, "coolton can't post in that conversation (it may not be a member). "
                               "Pick \"In a DM, just to me\" instead, or invite coolton.")
        return
    text = _ask_text(user_id, target, permalink, prompt)
    if steered_into_active_run(client, logger, target.channel_id, target.thread_ts, text, user_id, posted["ts"]):
        return
    history = conversation_store.get_history(target.channel_id, target.thread_ts)
    if history is None and target.has_thread:
        from thread_context.thread_history import build_thread_context

        history = build_thread_context(client, target.channel_id, target.thread_ts, exclude_ts=posted["ts"])
    _run_turn(client, context, user_id, team_id, target.channel_id, target.thread_ts, posted["ts"], text, history)


def _thread_history_for_dm(client, target: Target, dm: str):
    """The message's thread as context for a DM answer, only when that channel could be
    read from the DM anyway (public and untagged); else None."""
    if not target.has_thread:
        return None
    from agent.slack_access import channel_read_error

    if channel_read_error(target.channel_id, dm, target.thread_ts):
        return None
    from thread_context.thread_history import build_thread_context

    history = build_thread_context(client, target.channel_id, target.thread_ts)
    return history[-THREAD_CONTEXT_LIMIT:] if history else None


def _start_in_dm(client, context, user_id: str, team_id: str, dm: str, target: Target,
                 headline: str, text: str) -> None:
    root = client.chat_postMessage(channel=dm, text=f"{headline}\n{_quote(target.text, MODAL_QUOTE_LIMIT)}")
    history = _thread_history_for_dm(client, target, dm)
    _run_turn(client, context, user_id, team_id, dm, root["ts"], root["ts"], text, history)


def _ask_in_dm(client, context, user_id: str, team_id: str, target: Target, prompt: str) -> None:
    dm = _dm_channel(client, user_id)
    permalink = _permalink(client, target)
    headline = f"You asked about {_this_message(permalink)} {_source(target)}: {_clip(prompt, 300)}"
    _start_in_dm(client, context, user_id, team_id, dm, target, defuse_mass_mentions(headline),
                 _ask_text(user_id, target, permalink, prompt))


def _locale(client, user_id: str) -> str:
    try:
        return (client.users_info(user=user_id, include_locale=True).get("user") or {}).get("locale") or ""
    except Exception:
        return ""


def _explain_or_translate(client, context, body: dict, user_id: str, dm: str, target: Target,
                          callback: str) -> None:
    permalink = _permalink(client, target)
    message = f"{_this_message(permalink)} {_source(target)}"
    quoted = _quote(target.text, PROMPT_QUOTE_LIMIT)
    if callback == TRANSLATE:
        locale = _locale(client, user_id)
        language = (f"the language of their Slack locale, `{locale}`" if locale
                    else "English, unless they've written to you in another language")
        headline = f"Translating {message}:"
        text = (f"[<@{user_id}> used the \"Translate with coolton\" shortcut. Translate the message below "
                f"into {language}. Keep code, links, mentions and emoji as they are. If it's already in "
                f"that language, say so in one line and explain anything unclear in it instead.]\n"
                f"The message, {message}:\n{quoted}")
    else:
        headline = f"Explaining {message}:"
        text = (f"[<@{user_id}> used the \"Explain with coolton\" shortcut. Explain the message below "
                "plainly and briefly: what it means, and any slang, acronyms, in-jokes or Hack Club terms "
                "(programs, YSWS, events, channels). Look Hack Club things up with ysws_lookup_tool or a "
                "search when you're not sure rather than guessing. The rest of its thread, when there is "
                f"one, is above as context.]\nThe message, {message}:\n{quoted}")
    team_id = (body.get("user") or {}).get("team_id") or (body.get("team") or {}).get("id") or ""
    _start_in_dm(client, context, user_id, team_id, dm, target, headline, text)


def register(app) -> None:
    for callback in (ASK, EXPLAIN, TRANSLATE):
        app.shortcut(callback)(handle_message_shortcut)
    app.view(ASK_SUBMIT)(handle_ask_submit)
