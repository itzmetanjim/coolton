"""Channel watches: standing triggers on a whole channel (agent.triggers.create_watch).
Listed and cancelled with the other triggers (list_triggers_tool, cancel_trigger_tool).

Registered on the agent in agent.agent; nothing here imports agent.agent.
"""

from pydantic_ai import RunContext

from agent.deps import AgentDeps


def create_channel_watch_tool(ctx: RunContext[AgentDeps], channel: str, kind: str, prompt: str,
                              sender: str = "humans", keywords: list[str] | None = None, emoji: str = "",
                              preflight: str = "", hourly_cap: int = 5, reply_in_thread: bool = False) -> str:
    """Watch a Slack channel and run a prompt each time something matches ("whenever someone
    posts about a bug in #bugs, summarize it here", "when anyone reacts :ticket: to a message
    in #help, file it"). Unlike create_trigger_tool it keeps firing: once per matching
    message, at most `hourly_cap` times an hour, for 30 days. Each fire runs the prompt as a
    new turn credited to the requester, in THIS thread with a link to the message.

    Before calling, confirm the exact filter with the requester if their wording leaves it
    unclear (who counts, which words). Afterwards tell them the filter this returns,
    word for word.

    Args:
        channel: The watched channel: its id (C...), a <#C...> mention or its link. coolton
            must already be in it.
        kind: "channel_message" (each new top-level message that passes the filter) or
            "channel_emoji" (each message that gets `emoji` as a reaction).
        prompt: What coolton should do each time, self-contained (it's run later).
        sender: channel_message only: whose messages count: "humans" (default), "bots",
            "anyone", "user:U..." (one person) or "bot:B..." (one bot's bot id).
        keywords: channel_message only: the message must contain at least one of these
            (case-insensitive, anywhere in the text). Empty: every message from `sender`.
        emoji: channel_emoji only: the reaction's name, like "ticket" or "rotating_light".
        preflight: channel_message only, optional: a yes/no question a small model answers
            about each matching message first ("Is this a bug report?"); it fires only on yes.
        hourly_cap: Most fires an hour, 1 to 20 (default 5).
        reply_in_thread: Answer in the matched message's own thread instead of here. Only
            the channel's creator or a coolton admin may turn this on.
    """
    from agent.triggers import create_watch
    from agent.turn_guard import admin_rights, standing_task_refusal
    from agent.usage_budget import person_of

    if refused := standing_task_refusal(ctx.deps, "a channel watch"):
        return refused
    return create_watch(ctx.deps.client, person_of(ctx.deps), ctx.deps.channel_id, ctx.deps.thread_ts, channel,
                        kind, prompt, sender=sender, keywords=keywords, emoji=emoji, preflight=preflight,
                        hourly_cap=hourly_cap, reply_in_thread=reply_in_thread,
                        admin=admin_rights(ctx.deps, person_of(ctx.deps)))
