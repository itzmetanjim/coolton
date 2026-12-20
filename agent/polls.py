"""Polls: a question with vote buttons whose tallies update live in the message.

create_poll_tool posts the poll in the thread; each click on a Vote button
(listeners.actions.poll_actions) records the vote and edits the message with the new
counts. One choice per person by default (clicking another option moves your vote,
clicking yours again takes it back), or several with multiple_choice. Voters are named
under each option unless the poll is anonymous. Whoever made it (or an admin) can
close it, which freezes the tallies. Slack only: the web chat has one person in it.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

POLLS_FILE = "polls.json"
MAX_OPTIONS = 10
MAX_OPTION_CHARS = 75
MAX_QUESTION_CHARS = 300
KEEP_DAYS = 30
BAR_WIDTH = 12
NAMES_SHOWN = 8

VOTE_ACTION = "poll_vote"
CLOSE_ACTION = "poll_close"

_lock = threading.Lock()


def _load() -> dict:
    polls = load_json(POLLS_FILE)
    cutoff = time.time() - KEEP_DAYS * 86400
    return {pid: p for pid, p in polls.items() if isinstance(p, dict) and p.get("created_at", 0) > cutoff}


def _save(polls: dict) -> None:
    save_json(POLLS_FILE, polls)


def _bar(share: float) -> str:
    filled = round(share * BAR_WIDTH)
    return "█" * filled + "░" * (BAR_WIDTH - filled)


def tallies(poll: dict) -> list[list[str]]:
    """Voters for each option, in order."""
    voters: list[list[str]] = [[] for _ in poll["options"]]
    for user_id, picks in poll.get("votes", {}).items():
        for i in picks:
            if 0 <= i < len(voters):
                voters[i].append(user_id)
    return voters


def blocks(poll: dict) -> list[dict]:
    voters = tallies(poll)
    people = len(poll.get("votes", {}))
    total_votes = sum(len(v) for v in voters)
    out = [{"type": "section", "text": {"type": "mrkdwn", "text": f"*📊 {poll['question']}*"}}]
    for i, (option, who) in enumerate(zip(poll["options"], voters)):
        share = len(who) / total_votes if total_votes else 0
        line = f"*{option}*\n`{_bar(share)}` {len(who)} vote{'s' if len(who) != 1 else ''}"
        if total_votes:
            line += f" ({share:.0%})"
        if who and not poll.get("anonymous"):
            line += "\n" + " ".join(f"<@{u}>" for u in who[:NAMES_SHOWN])
            if len(who) > NAMES_SHOWN:
                line += f" +{len(who) - NAMES_SHOWN}"
        section = {"type": "section", "text": {"type": "mrkdwn", "text": line}}
        if not poll.get("closed"):
            section["accessory"] = {"type": "button", "action_id": f"{VOTE_ACTION}_{i}", "value": f"{poll['id']}:{i}",
                                    "text": {"type": "plain_text", "text": "Vote"}}
        out.append(section)
    rules = "pick any" if poll.get("multiple") else "one choice"
    if poll.get("anonymous"):
        rules += " · anonymous"
    status = "closed" if poll.get("closed") else rules
    out.append({"type": "context", "elements": [{"type": "mrkdwn",
                "text": f"{people} {'person' if people == 1 else 'people'} voted · {status} · poll by <@{poll['creator']}>"}]})
    if not poll.get("closed"):
        out.append({"type": "actions", "elements": [{
            "type": "button", "action_id": CLOSE_ACTION, "value": poll["id"], "text": {"type": "plain_text", "text": "Close poll"},
            "confirm": {"title": {"type": "plain_text", "text": "Close this poll?"},
                        "text": {"type": "mrkdwn", "text": "Nobody can vote after this. Only whoever made it can close it."},
                        "confirm": {"type": "plain_text", "text": "Close"}, "deny": {"type": "plain_text", "text": "Cancel"}},
        }]})
    return out


def create(client, channel_id: str, thread_ts: str, creator: str, question: str, options: list[str],
           multiple: bool = False, anonymous: bool = False) -> str:
    question = " ".join((question or "").split())
    options = [" ".join(str(o).split()) for o in (options or []) if str(o).strip()]
    if not question:
        return "Error: the poll needs a question."
    if len(question) > MAX_QUESTION_CHARS:
        return f"Error: the question is too long (max {MAX_QUESTION_CHARS} characters)."
    if not 2 <= len(options) <= MAX_OPTIONS:
        return f"Error: a poll needs 2 to {MAX_OPTIONS} options."
    if any(len(o) > MAX_OPTION_CHARS for o in options):
        return f"Error: keep each option under {MAX_OPTION_CHARS} characters."
    if len({o.lower() for o in options}) != len(options):
        return "Error: two options are the same."
    from agent.mentions import defuse_mass_mentions

    poll = {"id": uuid.uuid4().hex[:8], "channel_id": channel_id, "thread_ts": thread_ts or "", "ts": "",
            "creator": creator, "question": defuse_mass_mentions(question),
            "options": [defuse_mass_mentions(o) for o in options], "multiple": bool(multiple),
            "anonymous": bool(anonymous), "votes": {}, "closed": False, "created_at": time.time()}
    try:
        response = client.chat_postMessage(channel=channel_id, thread_ts=thread_ts or None, blocks=blocks(poll),
                                           text=f"Poll: {poll['question']}")
    except Exception as e:
        error = getattr(getattr(e, "response", None), "data", None) or str(e)
        return f"Error: Slack refused the poll: {error}"
    poll["ts"] = response["ts"]
    with _lock:
        polls = _load()
        polls[poll["id"]] = poll
        _save(polls)
    return (f"Posted poll `{poll['id']}` in the thread. Votes update it live; use poll_results_tool with "
            "this id to read the results later.")


def vote(poll_id: str, option: int, user_id: str, message_ts: str) -> tuple[dict | None, str]:
    """Record a click on the poll's message `message_ts`; returns (the updated poll, "")
    or (None, why not)."""
    with _lock:
        polls = _load()
        poll = polls.get(poll_id)
        if not poll:
            return None, "This poll has expired."
        if message_ts != poll.get("ts"):  # a copy of its button someone else posted
            return None, "That button isn't on this poll's message."
        if poll.get("closed"):
            return None, "This poll is closed."
        if not 0 <= option < len(poll["options"]):
            return None, "That option doesn't exist."
        picks = list(poll["votes"].get(user_id, []))
        if option in picks:
            picks.remove(option)  # clicking your own vote takes it back
        elif poll.get("multiple"):
            picks.append(option)
        else:
            picks = [option]
        if picks:
            poll["votes"][user_id] = sorted(picks)
        else:
            poll["votes"].pop(user_id, None)
        _save(polls)
        return dict(poll), ""


def close(poll_id: str, user_id: str, admin=None) -> tuple[dict | None, str]:
    from agent.admin_alerts import is_admin

    with _lock:
        polls = _load()
        poll = polls.get(poll_id)
        if not poll:
            return None, f"Error: no poll `{poll_id}`."
        if poll["creator"] != user_id and not (admin or (lambda: is_admin(user_id)))():
            return None, "Error: only whoever made the poll can close it."
        poll["closed"] = True
        _save(polls)
        return dict(poll), ""


def results_text(poll_id: str) -> str:
    with _lock:
        poll = _load().get(poll_id)
    if not poll:
        return f"Error: no poll `{poll_id}` (polls are kept {KEEP_DAYS} days)."
    voters = tallies(poll)
    lines = [f"Poll `{poll_id}`: {poll['question']} ({'closed' if poll.get('closed') else 'open'}, "
             f"{len(poll['votes'])} {'person' if len(poll['votes']) == 1 else 'people'} voted)"]
    for option, who in sorted(zip(poll["options"], voters), key=lambda x: -len(x[1])):
        names = "" if poll.get("anonymous") or not who else ": " + ", ".join(f"<@{u}>" for u in who)
        lines.append(f"- {option}: {len(who)}{names}")
    return "\n".join(lines)


def refresh_message(client, poll: dict) -> None:
    """Edit the poll's message to show its current state. Never raises."""
    try:
        client.chat_update(channel=poll["channel_id"], ts=poll["ts"], blocks=blocks(poll),
                           text=f"Poll: {poll['question']}")
    except Exception:
        logger.exception("Couldn't update poll %s", poll.get("id"))
