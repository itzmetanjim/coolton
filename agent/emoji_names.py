"""Other names to try when Slack rejects a reaction's emoji name (invalid_name).

Models often use an emoji's official Unicode name where Slack knows it by a short alias
(light_bulb for bulb), drop part of it (zipper_mouth for zipper_mouth_face), or add
colons. These are the same emoji under the names Slack might know it by, from the
`emoji` package's data (official names plus their GitHub-style aliases, which are what
Slack's built-in names mostly are). No guessing by spelling: "clock" isn't "lock".
"""
from __future__ import annotations

import functools

# Reacted with instead when no name for the emoji works: coolton's "seen it".
FALLBACK = "eyes"


_SKIN_TONES = {"\U0001F3FB": 2, "\U0001F3FC": 3, "\U0001F3FD": 4, "\U0001F3FE": 5, "\U0001F3FF": 6}


def from_unicode(value: str) -> str | None:
    """Slack's name for an emoji given as the character itself (🧮 -> abacus,
    👍🏽 -> +1::skin-tone-4), or None if `value` isn't one emoji."""
    import emoji

    char = value.strip()
    tone = next((t for c, t in _SKIN_TONES.items() if c in char), None)
    for c in _SKIN_TONES:
        char = char.replace(c, "")
    data = emoji.EMOJI_DATA.get(char) or emoji.EMOJI_DATA.get(char.replace("\ufe0f", ""))
    if not data:
        return None
    names = [*data.get("alias", []), data["en"]]
    name = _clean(names[0])
    return f"{name}::skin-tone-{tone}" if tone else name


def _clean(name: str) -> str:
    base, sep, tone = name.strip().strip(":").strip().partition("::")
    base = base.lower().replace(" ", "_").replace("-", "_").replace("’", "")
    return f"{base}::{tone.lower()}" if sep and tone else base


def normalize(name: str) -> str:
    """A reaction name as Slack wants it: no colons or spaces, lowercase; an emoji
    character itself becomes its name."""
    return from_unicode(name) or _clean(name)


@functools.cache
def _names_by_name() -> dict[str, tuple[str, ...]]:
    import emoji

    index: dict[str, tuple[str, ...]] = {}
    for data in emoji.EMOJI_DATA.values():
        names = tuple(dict.fromkeys(_clean(n) for n in [*data.get("alias", []), data["en"]]))
        for name in names:
            index.setdefault(name, names)
    return index


def alternatives(name: str, limit: int = 3) -> list[str]:
    """Names to try after `name` was rejected, best first (not including `name`)."""
    wanted = normalize(name)
    found = [wanted]
    index = _names_by_name()
    for key in (wanted, f"{wanted}_face"):
        found.extend(index.get(key, ()))
    return [n for n in dict.fromkeys(found) if n and n != name][:limit]
