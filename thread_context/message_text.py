"""What a Slack message says beyond its `text`: forwards, bot cards and Block Kit.

coolton read only a message's `text`. A forwarded message (an attachment with is_share)
usually has none of its own, so a forward with no comment reached coolton as an empty
message, or not at all; a GitHub or CI bot puts its card in attachments or blocks with a
one-line fallback in `text`; link previews were invisible. extra_text renders those as
plain text to go after `text`, for the message being answered (listeners.events) and for
earlier messages in the thread (thread_context.thread_history).
"""

from __future__ import annotations

_MAX_EXTRA = 6000
_MAX_PREVIEW = 400


def clip(text: str | None, limit: int) -> str:
    """`text` stripped, cut to `limit` characters with an ellipsis."""
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _rich_text(element: dict) -> str:
    """Plain text of a rich_text block (or one of its sections, lists, quotes)."""
    kind = element.get("type")
    if kind == "text":
        return element.get("text", "")
    if kind == "link":
        return element.get("text") or element.get("url", "")
    if kind == "user":
        return f"<@{element.get('user_id', '')}>"
    if kind == "channel":
        return f"<#{element.get('channel_id', '')}>"
    if kind == "emoji":
        return f":{element.get('name', '')}:"
    if kind == "usergroup":
        return f"<!subteam^{element.get('usergroup_id', '')}>"
    if kind == "broadcast":
        return f"<!{element.get('range', 'here')}>"
    inner = "".join(_rich_text(e) for e in element.get("elements") or [] if isinstance(e, dict))
    if kind == "rich_text_list":
        return "\n".join(f"- {_rich_text(e)}" for e in element.get("elements") or [] if isinstance(e, dict))
    if kind == "rich_text_preformatted":
        return f"```\n{inner}\n```"
    if kind == "rich_text_quote":
        return "\n".join(f"> {line}" for line in inner.splitlines())
    if kind == "rich_text":
        return "\n".join(_rich_text(e) for e in element.get("elements") or [] if isinstance(e, dict))
    return inner


def _text_obj(obj) -> str:
    return obj.get("text", "") if isinstance(obj, dict) else ""


def blocks_text(blocks) -> str:
    """Plain text of Block Kit blocks: sections, headers, context, rich text, buttons'
    labels and images' alt text."""
    lines = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "rich_text":
            lines.append(_rich_text(block))
        elif kind == "header":
            lines.append(f"*{_text_obj(block.get('text'))}*")
        elif kind == "section":
            if block.get("text"):
                lines.append(_text_obj(block["text"]))
            fields = [_text_obj(f) for f in block.get("fields") or []]
            if fields:
                lines.append("\n".join(f for f in fields if f))
        elif kind == "context":
            parts = [_text_obj(e) or e.get("alt_text", "") for e in block.get("elements") or [] if isinstance(e, dict)]
            lines.append(" · ".join(p for p in parts if p))
        elif kind == "actions":
            labels = [_text_obj(e.get("text")) for e in block.get("elements") or [] if isinstance(e, dict)]
            labels = [label for label in labels if label]
            if labels:
                lines.append("[buttons: " + ", ".join(labels) + "]")
        elif kind == "image":
            lines.append(f"[image: {block.get('alt_text') or block.get('title', {}).get('text', '') or 'image'}]")
        elif kind == "markdown":
            lines.append(block.get("text", ""))
    return "\n".join(line for line in lines if line and line.strip())


def _attachment_text(att: dict) -> str:
    if att.get("is_share") or att.get("is_msg_unfurl"):
        who = att.get("author_name") or att.get("author_subname") or "someone"
        if att.get("author_id"):
            who = f"{who} (<@{att['author_id']}>)"
        where = f" in <#{att['channel_id']}>" if att.get("channel_id") else ""
        body = att.get("text") or blocks_text(_message_blocks(att)) or att.get("fallback", "")
        files = ", ".join(f.get("name") or f.get("title") or "file" for f in att.get("files") or [] if isinstance(f, dict))
        lines = [f"[forwarded message from {who}{where}]", body.strip()]
        if files:
            lines.append(f"[its attachments: {files}]")
        if att.get("from_url"):
            lines.append(f"[link: {att['from_url']}]")
        return "\n".join(line for line in lines if line)
    if att.get("blocks"):
        rendered = blocks_text(att["blocks"])
        if rendered:
            return rendered
    lines = []
    if att.get("pretext"):
        lines.append(att["pretext"])
    title = att.get("title") or ""
    if title:
        link = att.get("title_link") or att.get("from_url") or ""
        lines.append(f"*{title}*" + (f" ({link})" if link else ""))
    body = att.get("text") or ""
    if att.get("service_name") or att.get("original_url"):
        # A link preview: the page's own words, kept short.
        body = clip(body, _MAX_PREVIEW)
        if not title and not body:
            return ""
    if body:
        lines.append(body)
    for field in att.get("fields") or []:
        if isinstance(field, dict) and (field.get("title") or field.get("value")):
            lines.append(f"{field.get('title', '')}: {field.get('value', '')}".strip(": "))
    if att.get("footer"):
        lines.append(f"_{att['footer']}_")
    if not lines and att.get("fallback"):
        lines.append(att["fallback"])
    return "\n".join(line for line in lines if line.strip())


def _message_blocks(att: dict) -> list:
    blocks = []
    for item in att.get("message_blocks") or []:
        blocks.extend((item.get("message") or {}).get("blocks") or [])
    return blocks


def extra_text(msg: dict) -> str:
    """Everything a message shows besides its `text`, as text to append ("" if nothing)."""
    text = (msg.get("text") or "").strip()
    pieces = []
    for att in msg.get("attachments") or []:
        if isinstance(att, dict):
            rendered = _attachment_text(att)
            if rendered and rendered.strip() not in text:
                pieces.append(rendered)
    # A person's blocks are their rich text, the same words as `text`; a bot's (or a
    # message with no text) are the content itself.
    is_bot = bool(msg.get("bot_id")) or msg.get("subtype") == "bot_message"
    if msg.get("blocks") and (is_bot or not text):
        rendered = blocks_text(msg["blocks"])
        if rendered and rendered.strip() != text and not (text and rendered.strip() in text):
            pieces.append(rendered)
    if not pieces:
        return ""
    return "\n\n" + clip("\n\n".join(pieces), _MAX_EXTRA)


def attachments_note(msg: dict) -> str:
    """" [attachments: name (F123), ...]" for a Slack message's files ("" if none), so the
    model knows they're there even when it hasn't opened them, and how to."""
    files = [f for f in (msg.get("files") or []) if isinstance(f, dict)]
    if not files:
        return ""
    described = ", ".join(
        f"{f.get('name') or f.get('title') or f.get('filetype') or 'file'} ({f.get('id', '?')})" for f in files
    )
    return f" [attachments: {described}; not opened: download_attachments_to_sandbox or get_slack_file_tool]"


def full_text(msg: dict) -> str:
    """A message's text followed by what it shows besides (extra_text)."""
    return ((msg.get("text") or "") + extra_text(msg)).strip()
