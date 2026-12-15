"""The usage tip under coolton's replies in Slack: one random feature from
agent.feature_guide, with a "learn more" link to its section of the guide canvas
(agent.feature_guide_canvas), so people find features they didn't know about.

listeners.events.turn adds it under the "_done in X.Xs_" line of a person's own turn
only: never on automated, scheduled or trigger wake turns, or on error replies. Each
person can turn tips off (agent.user_prefs, App Home and web settings). Nobody gets the
same tip twice in a row; the last one each person saw is kept in memory, so a restart
can at worst repeat one.
"""
from __future__ import annotations

import logging
import random
import threading

from agent import feature_guide

logger = logging.getLogger(__name__)

_last_tip: dict[str, str] = {}
_lock = threading.Lock()


def choose(user_id: str, rng: random.Random | None = None) -> feature_guide.Feature | None:
    """A random tip feature for `user_id`, never the one they saw last."""
    features = feature_guide.tip_features()
    with _lock:
        previous = _last_tip.get(user_id)
        candidates = [f for f in features if f.id != previous] or features
        if not candidates:
            return None
        feature = (rng or random).choice(candidates)
        _last_tip[user_id] = feature.id
    return feature


def tip_text(user_id: str, rng: random.Random | None = None) -> str:
    """The tip line for `user_id`'s reply, or "" when they turned tips off (or anything
    goes wrong: a tip is never worth failing a reply over)."""
    try:
        from agent.user_prefs import tips_enabled

        if not user_id or not tips_enabled(user_id):
            return ""
        feature = choose(user_id, rng)
        if feature is None:
            return ""
        from agent.feature_guide_canvas import section_url

        url = section_url(feature.id)
        return f":bulb: _{_escape(feature.tip)}_" + (f" <{url}|learn more>" if url else "")
    except Exception:
        logger.exception("Couldn't pick a usage tip")
        return ""


def _escape(text: str) -> str:
    """Slack mrkdwn reads `<...>` as a link or mention: a tip like `!btw <question>` has to
    show its brackets as text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def forget() -> None:
    """Drop every remembered last tip (tests)."""
    with _lock:
        _last_tip.clear()
