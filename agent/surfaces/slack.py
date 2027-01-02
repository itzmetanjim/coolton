"""Slack implementation of agent.surface.Surface."""

from __future__ import annotations

import logging
from typing import Any

from agent.redact import redact as _redact

logger = logging.getLogger(__name__)


class SlackSurface:
    name = "slack"

    def __init__(self, client, channel_id: str, thread_ts: str, message_ts: str, user_token: str | None = None):
        self.client = client
        self.channel_id = channel_id
        self.thread_ts = thread_ts
        self.message_ts = message_ts
        self.user_token = user_token

    def post_text(self, text: str) -> None:
        from agent.mentions import defuse_mass_mentions
        from agent.message_split import split_markdown

        try:
            # Split into parts that each fit one message (markdown_text caps at 12,000 chars).
            for part in split_markdown(defuse_mass_mentions(_redact(text, context="send_message"))):
                self.client.chat_postMessage(
                    channel=self.channel_id,
                    # thread_ts="" is a code channel's channel-level conversation
                    # (agent.code_channel_store) — coerce to None so it posts at
                    # channel level instead of threading under a "" ts.
                    thread_ts=self.thread_ts or None,
                    markdown_text=part,
                )
        except Exception as e:
            logger.warning(f"Failed to post message: {e}")

    def post_final(self, text: str) -> None:
        # Streaming (say_stream) is handled by listeners.events.turn directly, since it
        # needs Bolt's SayStream object — this is the non-streaming fallback path only.
        self.post_text(text)

    def post_error(self, text: str) -> None:
        """`text` is already what the person should read (agent.turn_errors, a refusal):
        posted as is, with a warning sign in front."""
        text = _redact(text)
        try:
            self.client.chat_postMessage(
                channel=self.channel_id,
                thread_ts=self.thread_ts or None,
                text=text if text.startswith(":warning:") else f":warning: {text}",
            )
        except Exception as e:
            logger.warning(f"Failed to post error: {e}")

    def post_image(self, image_url: str, alt_text: str) -> str | None:
        from agent.agent import _post_image_to_channel
        return _post_image_to_channel(self.channel_id, self.thread_ts, image_url, alt_text)

    def upload_file(self, content: bytes, filename: str, title: str = "", comment: str = "") -> str:
        """Post a file to the conversation as a Slack file (Slack's own upload). If Slack
        refuses the upload or doesn't share it here within a few seconds (it has dropped
        shares in this workspace), fall back to hosting it on the coolton web helper and
        posting the link."""
        from agent.mentions import defuse_mass_mentions

        label = title or filename
        comment = defuse_mass_mentions(_redact(comment, context="file comment")) if comment else ""
        try:
            resp = self.client.files_upload_v2(
                channel=self.channel_id, thread_ts=self.thread_ts or None, content=content,
                filename=filename, title=label, initial_comment=comment or None,
            )
            file_id = (resp.get("file") or {}).get("id") or ""
            if file_id and self._shared_here(file_id):
                return f"Uploaded {filename} to the thread."
            logger.warning("Slack didn't share the upload of %s in %s; posting it as a link",
                           filename, self.channel_id)
            if file_id:  # so it can't turn up later beside the link
                try:
                    self.client.files_delete(file=file_id)
                except Exception:
                    logger.debug("Couldn't delete the unshared upload %s", file_id, exc_info=True)
        except Exception as e:
            logger.warning("Uploading %s to Slack failed (%s); posting it as a link", filename, e)
        from agent.web64_client import upload_bytes

        url = upload_bytes(content, filename)
        return self.post_file_link(url, filename, title=title, comment=comment)

    def upload_image(self, content: bytes, filename: str, title: str = "", comment: str = "") -> str:
        """Post an image so it shows in the thread: uploaded as a Slack file, or, if Slack
        doesn't share the upload here within a few seconds (it has dropped shares in this
        workspace), as an image block of the file hosted on the coolton web helper."""
        from agent.mentions import defuse_mass_mentions

        label = title or filename
        comment = defuse_mass_mentions(_redact(comment, context="image comment")) if comment else ""
        try:
            resp = self.client.files_upload_v2(
                channel=self.channel_id, thread_ts=self.thread_ts or None, content=content,
                filename=filename, title=label, initial_comment=comment or None,
            )
            file_id = (resp.get("file") or {}).get("id") or ""
            if file_id and self._shared_here(file_id):
                return f"Uploaded {filename} to the thread as an image."
            logger.warning("Slack didn't share the upload of %s in %s; posting it as an image block",
                           filename, self.channel_id)
            if file_id:  # so it can't turn up later beside the image block
                try:
                    self.client.files_delete(file=file_id)
                except Exception:
                    logger.debug("Couldn't delete the unshared upload %s", file_id, exc_info=True)
        except Exception as e:
            logger.warning("Uploading %s to Slack failed (%s); posting it as an image block", filename, e)
        import mimetypes

        from agent.web64_client import upload_bytes

        url = upload_bytes(content, filename, mime=mimetypes.guess_type(filename)[0] or "")
        blocks = ([{"type": "markdown", "text": comment}] if comment else []) + [
            {"type": "image", "image_url": url, "alt_text": label[:2000],
             "title": {"type": "plain_text", "text": label[:2000]}}]
        try:
            self.client.chat_postMessage(channel=self.channel_id, thread_ts=self.thread_ts or None,
                                         text=f"{label}: {url}", blocks=blocks)
        except Exception as e:
            return self.post_file_link(url, filename, title=title, comment=comment) + f" (image block failed: {e})"
        return f"Posted {filename} in the thread as an image ({url})."

    def _shared_here(self, file_id: str, attempts: int = 8) -> bool:
        """Whether Slack shows the uploaded file in this conversation yet."""
        import time

        for attempt in range(attempts):
            try:
                shares = (self.client.files_info(file=file_id).get("file") or {}).get("shares") or {}
            except Exception:
                shares = {}
            if any(self.channel_id in (shares.get(kind) or {}) for kind in ("public", "private")):
                return True
            if attempt < attempts - 1:
                time.sleep(1)
        return False

    def post_file_link(self, url: str, filename: str, title: str = "", comment: str = "") -> str:
        label = title or filename
        message = f"{comment}\n\n📄 *{label}*: {url}" if comment else f"📄 *{label}*: {url}"
        post_kwargs = {"channel": self.channel_id, "text": message}
        if self.thread_ts:
            post_kwargs["thread_ts"] = self.thread_ts
        try:
            resp = self.client.chat_postMessage(**post_kwargs)
        except Exception as e:
            return f"File hosted at {url}, but posting the link failed: {e}"
        if not resp.get("ok"):
            return f"File hosted at {url}, but posting the link failed: {resp}"
        return f"Uploaded {filename} and posted the link in the thread."

    def post_embed(self, url: str, title: str, text: str, thumbnail_url: str | None = None) -> str:
        from agent.agent import send_web_embed
        kwargs = {"channel_id": self.channel_id, "text": text, "url": url, "title": title, "thread_ts": self.thread_ts}
        if thumbnail_url:
            kwargs["thumbnail_url"] = thumbnail_url
        return send_web_embed(**kwargs)

    def post_card(self, blocks: list, text: str) -> str:
        from agent.mentions import defuse_args
        from agent.tools.json_render_card import redacted

        try:
            resp = self.client.chat_postMessage(
                channel=self.channel_id, thread_ts=self.thread_ts or None,
                blocks=defuse_args(redacted(blocks)), text=defuse_args(redacted(text)),
            )
        except Exception as e:
            error = getattr(getattr(e, "response", None), "data", None) or str(e)
            return f"Error: Slack refused the card: {error}"
        if not resp.get("ok"):
            return f"Error: Slack refused the card: {resp.get('error')}"
        return "Posted the card in the thread."

    def react(self, emoji_name: str) -> str:
        """React to the message. A name Slack doesn't know (invalid_name: the model made it
        up, or used the emoji's Unicode name instead of Slack's) is tried under the same
        emoji's other names, then becomes :eyes:, and either way reads as done, not as an
        error: the result shows in the plan block, and models echoed "Could not add
        reaction: invalid_name" into their replies."""
        from slack_sdk.errors import SlackApiError

        from agent import emoji_names

        emoji_name = emoji_names.normalize(emoji_name) or emoji_names.FALLBACK
        for name in dict.fromkeys([emoji_name, *emoji_names.alternatives(emoji_name), emoji_names.FALLBACK]):
            try:
                self.client.reactions_add(channel=self.channel_id, timestamp=self.message_ts, name=name)
            except SlackApiError as e:
                error = e.response["error"]
                if error == "invalid_name":
                    continue
                if error == "already_reacted":
                    # Not a failure — the reaction is already there, which is the
                    # end state add_emoji_reaction wants. Framing this as an error
                    # (the way every other Slack API failure is reported) reads as
                    # something to retry or escalate, and a model that takes "if a
                    # tool returns an error, don't silently fall back" seriously
                    # will loop calling this again instead of moving on.
                    return f"Already reacted with :{name}: (no action needed, proceed)."
                return f"Could not add reaction: {error}"
            except Exception as e:
                return f"Could not add reaction: {e}"
            if name == emoji_name:
                return f"Reacted with :{name}:"
            if name == emoji_names.FALLBACK:
                return (f"Reacted with :{name}: instead (this workspace has no :{emoji_name}: emoji). "
                        "Done; nothing to mention.")
            return f"Reacted with :{name}: (Slack's name for :{emoji_name}:)."
        return "Didn't react (Slack knows none of those emoji names). Nothing to mention; carry on."

    def remove_reaction(self, emoji_name: str, timestamp: str = "") -> str:
        from agent.tools.slack_info import remove_emoji_reaction
        return remove_emoji_reaction(self.channel_id, timestamp or self.message_ts, emoji_name)

    def download_attachments(self, sandbox: Any, limit: int = 20) -> str:
        from agent.agent import download_slack_attachments
        return download_slack_attachments(self.channel_id, self.thread_ts, sandbox, self.user_token, limit)

    def summarize(self) -> str:
        from agent.tools.summarize_thread import summarize_thread
        return summarize_thread(self.channel_id, self.thread_ts, self.user_token)

    def set_engaged(self, engaged: bool) -> str:
        from agent.leave_thread_store import join_thread, leave_thread
        return join_thread(self.channel_id, self.thread_ts) if engaged else leave_thread(self.channel_id, self.thread_ts)

    def build_hooks(self, deps: Any) -> Any | None:
        # Even when the plan message failed to post: the same hooks honor !stop, fold
        # in steering and checkpoint progress, and only skip the plan updates.
        from agent.plan_block import build_plan_hooks
        return build_plan_hooks()

    def set_model(self, deps: Any, model_used: str) -> None:
        # No-op: agent.plan_block.set_model_task already renders this straight
        # into the Slack plan block without going through the surface.
        pass

    def finish_turn(self, deps: Any) -> None:
        # No-op: the plan block's own complete_plan_message/set_plan_error calls
        # already convey "this turn is done" for Slack.
        pass
