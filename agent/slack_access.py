"""Who may read what, and which Slack Web API methods coolton will call for someone.

Every Slack read coolton does on a user's behalf runs as cooltonUser (or the
bot), which can see far more than the person asking — private channels it was
invited to, its own DMs, files shared anywhere it can see. The rule, applied
the same way by every tool that reads Slack content (read_conversation_history,
summarize_thread, list_channel_threads, search_slack, get_slack_file, the
generic slack_api_call tools, and the Slack MCP read tools):

- the conversation the request came from is always readable;
- otherwise only public, workspace-visible channels (and files shared in one,
  or uploaded by the requester) are.

The generic slack_api_call / slack_api_call_as_bot_tool additionally only call
methods on ALLOWED_API_METHODS — reads, posting (always footed, see
agent.attribution), reactions, pins, joining/leaving, uploads and channel
changes (which name who asked in the channel, see agent.change_notices, and
only for public channels or the current one) — never admin, deleting, or
token-management methods.
"""

from __future__ import annotations

import os
import re

import requests

from agent.tools.slack_search import assert_readable_channel
from agent.slack_api_url import SLACK_API


# Methods that read a channel's content — the channel must be readable (above).
CHANNEL_READ_METHODS = {
    "conversations.history",
    "conversations.replies",
    "conversations.info",
    "conversations.members",
    "reactions.get",
    "pins.list",
    "bookmarks.list",
    # these list across every channel coolton can see unless given one, so a
    # readable `channel` is required
    "files.list",
    "chat.scheduledMessages.list",
}

# Methods that read a file (canvases and lists are files to the API): the file
# must pass file_read_error, like get_slack_file. Method -> its file id parameter.
FILE_READ_METHODS = {
    "files.info": "file",
    "canvases.sections.lookup": "canvas_id",
    "slackLists.items.list": "list_id",
    "slackLists.items.info": "list_id",
    # makes a public link to the file, so the same rule as reading it
    "files.sharedPublicURL": "file",
}

# Methods that change a channel (each posts a notice there naming who asked, see
# agent.change_notices). The channel must be public or the one this conversation
# is in: changing a private channel from outside it would let anyone add themselves
# to it (conversations.invite) or act on a channel they can't see.
CHANNEL_CHANGE_METHODS = {
    "bookmarks.add",
    "bookmarks.edit",
    "conversations.archive",
    "conversations.invite",
    "conversations.kick",
    "conversations.rename",
    "conversations.setPurpose",
    "conversations.setTopic",
}

# Methods whose `types` must be public channels only, or they'd reveal private ones.
PUBLIC_CHANNELS_ONLY_METHODS = {"conversations.list", "users.conversations"}

# No delete methods: coolton doesn't delete Slack messages (see the system
# prompt's rules), and a deletion can't carry an attribution footer anyway.
ALLOWED_API_METHODS = (
    CHANNEL_READ_METHODS | set(FILE_READ_METHODS) | PUBLIC_CHANNELS_ONLY_METHODS | CHANNEL_CHANGE_METHODS
) | {
    # reads that don't expose channel content
    "auth.test",
    "auth.teams.list",
    "blocks.validate",
    "dnd.teamInfo",
    "team.preferences.list",
    "team.profile.get",
    "users.discoverableContacts.lookup",
    "workflows.featured.list",  # every channel in channel_ids must be readable
    "bots.info",
    "chat.getPermalink",
    "dnd.info",
    "emoji.list",
    "team.info",
    "usergroups.list",
    "usergroups.users.list",
    "users.getPresence",
    "users.info",
    "users.list",
    "users.lookupByEmail",
    "users.profile.get",
    # posting (footed by agent.attribution)
    "chat.meMessage",
    "chat.postEphemeral",
    "chat.postMessage",
    "chat.scheduleMessage",
    "chat.update",
    # lightweight channel actions
    "conversations.join",
    "conversations.leave",
    "conversations.open",
    "pins.add",
    "pins.remove",
    "reactions.add",
    "reactions.remove",
    # a new channel (with a notice naming who asked, agent.change_notices)
    "conversations.create",
    # uploading files (a share's initial_comment is footed by agent.attribution)
    "files.completeUploadExternal",
    "files.getUploadURLExternal",
    # only change coolton's own account
    "conversations.mark",
    "dnd.endDnd",
    "dnd.endSnooze",
    "dnd.setSnooze",
    "users.setPresence",
}

_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]+$")


def _channel_param(params: dict) -> str:
    value = params.get("channel") or params.get("channel_id") or ""
    return value if isinstance(value, str) else ""


def channel_read_error(channel_id: str, current_channel_id: str, thread_ts: str = "",
                       current_thread_ts: str = "", content: bool = True) -> str | None:
    """None if `channel_id` may be read for a request made in
    `current_channel_id`, else the reason it can't. A user id (reading
    cooltonUser's DM with that person) is never readable.

    `content`: reading messages (the thread `thread_ts`, or the whole channel), which a
    channel's RFC 2i tags can rule out (agent.rfc_tags.read_error); metadata (name,
    topic, description, members) is never restricted by them."""
    if not channel_id:
        return "a channel id is required."
    if _USER_ID_RE.match(channel_id):
        return "Reading DMs, private channels, or external conversations is not allowed."
    if channel_id != current_channel_id:
        denied = assert_readable_channel(channel_id, current_channel_id)
        if denied:
            return denied
    if content:
        from agent.rfc_tags import read_error

        return read_error(channel_id, current_channel_id, thread_ts, current_thread_ts)
    return None


# Methods that act in the channel they name (posting, reacting, pinning, uploading): never
# in a channel tagged no-agents-as-members (RFC 2i, agent.rfc_tags.member_error).
ACTING_METHODS = {
    "chat.meMessage", "chat.postEphemeral", "chat.postMessage", "chat.scheduleMessage", "chat.update",
    "pins.add", "pins.remove", "reactions.add", "reactions.remove", "files.completeUploadExternal",
}
# A conversation or user id, never a channel name (names are lowercase).
_CONVERSATION_ID = re.compile(r"^[A-Z][A-Z0-9_]+$")


def acting_target_error(target: str) -> str | None:
    """None if coolton may post (or otherwise act) in `target`, an id, a <#C...> mention or a
    #name, else why not (RFC 2i no-agents-as-members, agent.rfc_tags.member_error). A name
    is checked as the public channel it resolves to: Slack posts by name too, but a name's
    tags can't be looked up, so one that doesn't resolve is refused."""
    from agent import rfc_tags
    from agent.tools.slack_info import _resolve_channel_id

    target = (target or "").strip()
    if not _CONVERSATION_ID.match(target):
        resolved = _resolve_channel_id(target)
        if not _CONVERSATION_ID.match(resolved):
            return f"couldn't tell which channel {target!r} is: pass its id (C...), not its name"
        target = resolved
    if target[0] in "UW":  # a user id: a DM, which has no tags
        return None
    if target[0] not in "CDG" and not rfc_tags.tags_for(target).known:
        # Looks like an id but couldn't be read: it may be a name in capitals, which Slack
        # can still post to, so check the public channel of that name if there is one.
        resolved = _resolve_channel_id("#" + target.lower())
        if _CONVERSATION_ID.match(resolved):
            target = resolved
    return rfc_tags.member_error(target)


# Acting on an existing message: only in the conversation this turn is in. Elsewhere it
# would edit coolton's answer to someone else, or unpin in a channel the requester can't see.
_CURRENT_CONVERSATION_METHODS = {"chat.update", "pins.add", "pins.remove", "reactions.remove"}
_INTERACTIVE_TYPES = {
    "button", "checkboxes", "datepicker", "datetimepicker", "timepicker", "radio_buttons", "overflow",
    "static_select", "external_select", "users_select", "conversations_select", "channels_select",
    "multi_static_select", "multi_external_select", "multi_users_select", "multi_conversations_select",
    "multi_channels_select", "plain_text_input", "email_text_input", "url_text_input", "number_input",
    "rich_text_input", "file_input", "workflow_button",
}


def _has_interactive_element(value) -> bool:
    """Whether posted blocks (or legacy attachments) hold a control whose click reaches coolton's
    action handlers: anything interactive except a button that only opens a url."""
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except ValueError:
            return False
    if isinstance(value, list):
        return any(_has_interactive_element(v) for v in value)
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    # A url button still sends its action_id to coolton when clicked: only "link_" ones are inert.
    link = kind == "button" and value.get("url") and str(value.get("action_id") or "link_").startswith("link_")
    if kind in _INTERACTIVE_TYPES and not link:
        return True
    if "actions" in value and isinstance(value["actions"], list) and kind != "actions":
        # A legacy attachment's actions are interactive unless they're url links.
        if any(isinstance(a, dict) and not a.get("url") for a in value["actions"]):
            return True
    return any(_has_interactive_element(v) for k, v in value.items() if isinstance(v, (list, dict)))


# Content reads that are metadata only, which RFC 2i tags never restrict.
_METADATA_READS = {"conversations.info", "conversations.members"}


def api_error_note(res_json: dict) -> str:
    """Added to a Slack API error whose code invites a wrong explanation."""
    if res_json.get("error") == "cant_invite":
        return (" Slack only says this user can't be invited to this channel, not why, so don't "
                "name a cause such as the channel being private, and don't retry. Report the exact "
                "error and suggest the person joins themselves or asks someone who manages the channel.")
    return ""


def check_api_call(method: str, params: dict, current_channel_id: str, requester_id: str = "",
                   current_thread_ts: str = "") -> str | None:
    """None if slack_api_call(_as_bot_tool) may make this call, else an
    "Error: ..." string to hand back to the model."""
    if method not in ALLOWED_API_METHODS:
        return (
            f"Error: {method} is not on coolton's Slack API allowlist. Allowed methods: "
            f"{', '.join(sorted(ALLOWED_API_METHODS))}."
        )
    if "token" in params:
        return "Error: api_parameters must not include a token."
    channel = _channel_param(params)
    from agent import rfc_tags

    # Every channel-ish param, not just the first one set: Slack may act on the one not checked
    targets = list(dict.fromkeys(v for v in (params.get("channel"), params.get("channel_id"))
                                 if isinstance(v, str) and v))
    if method == "files.completeUploadExternal" and isinstance(params.get("channels"), str):
        targets += [c.strip() for c in params["channels"].split(",") if c.strip()]
    if method in ACTING_METHODS | CHANNEL_CHANGE_METHODS:
        for target in targets:
            denied = acting_target_error(target)
            if denied:
                return f"Error: {method} refused for {target}: {denied}."
    if method == "conversations.join" and channel:
        denied = rfc_tags.join_error(channel)
        if denied:
            return f"Error: conversations.join refused: {denied}."
    if method == "conversations.invite" and channel:
        own = {os.environ.get("COOLTON_BOT_ID"), os.environ.get("COOLTON_USER_ID")} - {None, ""}
        invited = {u.strip() for u in str(params.get("users") or "").split(",")}
        if own & invited:
            denied = rfc_tags.join_error(channel)
            if denied:
                return f"Error: conversations.invite refused: {denied}."
    if method in CHANNEL_READ_METHODS:
        thread = str(params.get("ts") or "") if method == "conversations.replies" else ""
        denied = channel_read_error(channel, current_channel_id, thread, current_thread_ts,
                                    content=method not in _METADATA_READS)
        if denied:
            return f"Error: {method} refused — {denied}"
    if method in CHANNEL_CHANGE_METHODS:
        denied = channel_read_error(channel, current_channel_id, content=False)
        if denied:
            return (
                f"Error: {method} refused for {channel or 'that channel'}: it must be a public channel or the "
                f"one this conversation is in ({denied})"
            )
    if method in _CURRENT_CONVERSATION_METHODS and channel != current_channel_id:
        return (f"Error: {method} only works in the conversation you're in ({current_channel_id}), "
                "not on messages elsewhere.")
    if _has_interactive_element(params.get("blocks")) or _has_interactive_element(params.get("attachments")):
        return ("Error: blocks you post can only have link buttons (with a url): another button or input "
                "would be handled as one of coolton's own.")
    if method == "files.completeUploadExternal" and "blocks" in params:
        return "Error: files.completeUploadExternal can't take blocks here; put the message in initial_comment."
    if method == "workflows.featured.list":
        channel_ids = params.get("channel_ids") or []
        if isinstance(channel_ids, str):
            channel_ids = [c.strip() for c in channel_ids.split(",") if c.strip()]
        if not channel_ids:
            return "Error: workflows.featured.list needs channel_ids."
        for channel_id in channel_ids:
            denied = channel_read_error(channel_id, current_channel_id)
            if denied:
                return f"Error: {method} refused for {channel_id} — {denied}"
    if method in FILE_READ_METHODS:
        file_id = params.get(FILE_READ_METHODS[method])
        if not isinstance(file_id, str) or not file_id:
            return f"Error: {method} needs {FILE_READ_METHODS[method]}."
        denied = file_read_error(file_id, current_channel_id, requester_id)
        if denied:
            return f"Error: {method} refused — {denied}"
    if method in PUBLIC_CHANNELS_ONLY_METHODS:
        types = {t.strip() for t in str(params.get("types") or "public_channel").split(",") if t.strip()}
        if types != {"public_channel"}:
            return f"Error: {method} may only list public channels (types=public_channel)."
    return None


def file_info_read_error(file_info: dict, current_channel_id: str, requester_id: str) -> str | None:
    """None if a file (Slack file, canvas, or list — all "files" to the API)
    may be read for this request: the requester uploaded it, it's shared in
    the current conversation, or it's shared in a public channel."""
    if requester_id and file_info.get("user") == requester_id:
        return None
    shares = file_info.get("shares") or {}
    public_shares = shares.get("public") or {}
    private_shares = shares.get("private") or {}
    shared_in = set(public_shares) | set(private_shares)
    for key in ("channels", "groups", "ims"):
        shared_in.update(file_info.get(key) or [])
    if current_channel_id and current_channel_id in shared_in:
        return None
    public_in = set(public_shares) | set(file_info.get("channels") or [])
    if public_in:
        # Readable through a public channel, unless every one it's in is tagged
        # no-agent-reads (RFC 2i: that channel's messages are never context elsewhere).
        from agent import rfc_tags

        if all(rfc_tags.tags_for(c).has(rfc_tags.READS) for c in public_in):
            return "that file is only shared in channels tagged `!--no-agent-reads--!` (RFC 2i)."
        return None
    if file_info.get("is_public"):
        return None
    return "that file isn't shared in this conversation or in a public channel, and you didn't upload it."


def fetch_file_info(file_id: str, token: str) -> tuple[dict | None, str | None]:
    """(file_info, None) from files.info, or (None, slack_error_code)."""
    try:
        resp = requests.get(
            f"{SLACK_API}/files.info",
            headers={"Authorization": f"Bearer {token}"},
            params={"file": file_id},
            timeout=10,
        )
        data = resp.json()
    except Exception as e:
        return None, f"request_failed: {e}"
    if not data.get("ok"):
        return None, data.get("error", "unknown")
    return data.get("file") or {}, None


def file_edit_error(file_id: str, current_channel_id: str) -> str | None:
    """None if a canvas or list may be edited from this conversation: it's shared in it.
    Being readable (shared in some public channel) isn't enough to edit it. Fails closed."""
    token = os.environ.get("SLACK_USER_TOKEN") or os.environ.get("SLACK_BOT_TOKEN", "")
    info, error = fetch_file_info(file_id, token)
    if info is None:
        return f"couldn't verify file {file_id} is shared here ({error}); refusing."
    shares = info.get("shares") or {}
    shared_in = set(shares.get("public") or {}) | set(shares.get("private") or {})
    for key in ("channels", "groups", "ims"):
        shared_in.update(info.get(key) or [])
    if current_channel_id and current_channel_id in shared_in:
        return None
    return "that canvas or list isn't shared in this conversation, so it's not yours to edit from here."


def file_read_error(file_id: str, current_channel_id: str, requester_id: str) -> str | None:
    """Look the file up (as cooltonUser, the identity that would read it) and
    apply file_info_read_error. Fails closed when the lookup fails."""
    token = os.environ.get("SLACK_USER_TOKEN") or os.environ.get("SLACK_BOT_TOKEN", "")
    info, error = fetch_file_info(file_id, token)
    if info is None:
        return f"couldn't verify file {file_id} is shared with you ({error}); refusing."
    return file_info_read_error(info, current_channel_id, requester_id)
