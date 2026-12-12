"""Live Hack Club YSWS ("You Ship, We Ship") data: which programs run now or soon,
and what their shops sell, for "what can I get for a laptop?" or "is Phantom still open?".

Programs come from hackclub.com's events API (ongoing and upcoming). Shops come from
each program's public data: Phantom, Taiyaki, TTY and Forge publish their whole shop,
Torque only a sample (the rest needs a login). Programs whose shop needs a login
aren't covered; the answer says so rather than guessing. Every source is fetched at
most once per CACHE_SECONDS, all at once, and one that fails is named in the result
while the others are still used.
"""

from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30 * 60
TIMEOUT_SECONDS = 12
MAX_ITEMS = 30
MAX_PROGRAMS = 25
USER_AGENT = "coolton-ysws-lookup"

_lock = threading.Lock()
_cache: dict[str, tuple[float, list[dict] | None, str]] = {}  # source -> (fetched_at, data, error)


def _get(url: str) -> requests.Response:
    response = requests.get(url, timeout=TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    return response


def _text(value) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", str(value or ""))).split())


def _events(status: str) -> list[dict]:
    data = _get(f"https://hackclub.com/api/v1/events?status={status}&limit=100").json().get("data") or []
    return [{
        "name": e.get("name", ""), "status": status, "description": _text(e.get("description")),
        "url": (e.get("url") or "").split("?")[0], "start": e.get("startDate") or "", "end": e.get("endDate") or "",
        "channel": f"#{e['slackChannel']}" if e.get("slackChannel") else "",
        "types": ", ".join(e.get("projectTypes") or []), "requirements": _text(e.get("requirements")),
        "in_person": (e.get("inPerson") or {}).get("location") or "",
    } for e in data if isinstance(e, dict) and e.get("name")]


def _phantom() -> list[dict]:
    items = []
    for p in _get("https://phantom.hackclub.com/api/shop").json().get("products") or []:
        if not p.get("available", True):
            continue
        notes = []
        if p.get("blackMarket"):
            notes.append("black-market item: listed, but needs black-market access to buy")
        if p.get("sale"):
            notes.append(f"on sale (regular {p['sale'].get('regularPriceHours')}h)")
        regional = {r: v.get("priceHours") for r, v in (p.get("prices") or {}).items() if isinstance(v, dict)}
        if len(set(regional.values())) > 1:
            notes.append("regional prices: " + ", ".join(f"{r} {h}h" for r, h in regional.items()))
        blocked = (p.get("countries") or {}).get("blocked") or []
        if blocked:
            notes.append("not in " + ", ".join(blocked))
        hours = p.get("priceHours")
        items.append({"name": p.get("name", ""), "description": _text(p.get("description")),
                      "price": f"{hours}h ({round(hours * 10)} fragments)" if isinstance(hours, (int, float)) else "",
                      "hours": hours, "notes": "; ".join(notes)})
    return items


def _taiyaki() -> list[dict]:
    return [{"name": i.get("name", ""), "description": _text(i.get("description")), "price": f"{i.get('cost')}h",
             "hours": i.get("cost"), "notes": ("only in " + ", ".join(i["regions"])) if i.get("regions") else ""}
            for i in _get("https://taiyaki.hackclub.com/api/shop/items").json()
            if i.get("isActive") and not i.get("isDraft")]


def _tty() -> list[dict]:
    data = _get("https://tty.hackclub.com/api/shop/catalog").json()
    rate = (data.get("rate") or {}).get("rate")
    items = []
    for p in data.get("prizes") or []:
        if not p.get("available"):
            continue
        shells = p.get("shells")
        hours = round(shells / rate, 1) if rate and isinstance(shells, (int, float)) else None
        name = f"{p.get('name', '')} ({p['per']})" if p.get("per") else p.get("name", "")
        items.append({"name": name, "description": _text(p.get("description")),
                      "price": f"{shells} shells" + (f" (~{hours}h at {rate} shells/h)" if hours is not None else ""),
                      "hours": hours, "notes": ""})
    return items


def _torque() -> list[dict]:
    return [{"name": i.get("name", ""), "description": _text(i.get("description")), "price": f"{i.get('price')} volts",
             "hours": None, "notes": "from the public sample; the full shop needs a login"}
            for i in _get("https://torque.hackclub.com/api/shop/marquee").json()]


def _forge() -> list[dict]:
    page = re.search(r'<script data-page="app"[^>]*>(.*?)</script>', _get("https://forge.hackclub.com/shop").text, re.S)
    if not page:
        raise ValueError("no shop data on forge.hackclub.com/shop")
    items = json.loads(html.unescape(page.group(1)))["props"]["shop_items"]
    return [{"name": i.get("name", ""), "description": _text(i.get("description")),
             "price": f"{i.get('coin_cost'):g} coins (rest-of-world price)" if isinstance(i.get("coin_cost"), (int, float)) else "",
             "hours": None, "notes": ""} for i in items]


SHOPS = {"phantom": _phantom, "taiyaki": _taiyaki, "tty": _tty, "torque": _torque, "forge": _forge}
_SOURCES = {"ongoing": lambda: _events("ongoing"), "upcoming": lambda: _events("upcoming"), **SHOPS}


def _load_all() -> dict[str, tuple[list[dict] | None, str]]:
    now = time.time()
    with _lock:
        stale = [name for name in _SOURCES if now - _cache.get(name, (0, None, ""))[0] > CACHE_SECONDS]

    def fetch(name):
        try:
            return name, _SOURCES[name](), ""
        except Exception as e:
            logger.warning("YSWS source %s failed: %s", name, e)
            return name, None, f"{type(e).__name__}: {e}"[:200]

    if stale:
        with ThreadPoolExecutor(max_workers=len(stale)) as pool:
            results = list(pool.map(fetch, stale))
        with _lock:
            for name, data, error in results:
                old = _cache.get(name)
                if data is None and old and old[1] is not None:
                    _cache[name] = (old[0], old[1], error)  # keep the last good copy, note the failure
                else:
                    _cache[name] = (time.time(), data, error)
    with _lock:
        return {name: (_cache[name][1], _cache[name][2]) for name in _SOURCES}


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9$]+", text.lower()) if len(w) > 1 or w.isdigit()]


def _score(query_words: list[str], *fields: str) -> int:
    haystack = " ".join(fields).lower()
    return sum(1 for w in query_words if w in haystack)


def _program_line(p: dict) -> str:
    dates = " to ".join(d for d in (p["start"], p["end"]) if d)
    bits = [f"*{p['name']}* ({p['status']}{', ' + dates if dates else ''})", p["description"]]
    for label, key in (("channel", "channel"), ("project types", "types"), ("requirements", "requirements"),
                       ("in person", "in_person"), ("site", "url")):
        if p.get(key):
            bits.append(f"{label}: {p[key]}")
    return "- " + " | ".join(b for b in bits if b)


def _item_line(shop: str, i: dict) -> str:
    line = f"- [{shop}] {i['name']}: {i['price'] or 'price not listed'}"
    if i["description"]:
        line += f" | {i['description'][:200]}"
    if i["notes"]:
        line += f" | {i['notes']}"
    return line


def lookup(query: str = "", program: str = "") -> str:
    """Matching programs and shop items, as text for the model."""
    data = _load_all()
    query_words = _words(query)
    program_key = re.sub(r"[^a-z0-9]", "", (program or "").lower())
    out: list[str] = []

    programs = [p for status in ("ongoing", "upcoming") for p in (data[status][0] or [])]
    if program_key:
        programs = [p for p in programs if program_key in re.sub(r"[^a-z0-9]", "", p["name"].lower())]
    elif query_words:
        programs = sorted((p for p in programs if _score(query_words, p["name"], p["description"], p["types"])),
                          key=lambda p: -_score(query_words, p["name"], p["description"], p["types"]))
    if programs:
        out.append(f"Programs ({len(programs)}):")
        out += [_program_line(p) for p in programs[:MAX_PROGRAMS]]
        if len(programs) > MAX_PROGRAMS:
            out.append(f"...and {len(programs) - MAX_PROGRAMS} more; narrow the query.")

    shops: dict[str, list[dict]] = {name: items for name in SHOPS if (items := data[name][0]) is not None}
    if program_key:
        shops = {name: items for name, items in shops.items() if name in program_key or program_key in name}
    matches: list[tuple[int, str, dict]] = []
    for name, items in shops.items():
        for i in items:
            score = _score(query_words, i["name"], i["description"]) if query_words else 1
            if score:
                matches.append((score, name, i))
    if program_key or query_words:
        matches.sort(key=lambda m: (-m[0], m[2]["hours"] if isinstance(m[2]["hours"], (int, float)) else 1e9))
        if matches:
            out.append(f"\nShop items ({len(matches)} match{'es' if len(matches) != 1 else ''}):")
            out += [_item_line(name, i) for _, name, i in matches[:MAX_ITEMS]]
            if len(matches) > MAX_ITEMS:
                out.append(f"...and {len(matches) - MAX_ITEMS} more; narrow the query.")
        elif query_words:
            out.append("\nNo shop item matched; try other words (\"grant\", \"computer\", a brand).")
    else:
        out.append("\nShops covered (ask with program= for one's items): " + ", ".join(
            f"{name} ({len(items)} items)" for name, items in shops.items()))

    if not out:
        out.append("Nothing matched.")
    failed = [f"{name} ({error})" for name, (_, error) in data.items() if error]
    out.append("\nSources: hackclub.com/api/v1/events, and the public shops of " + ", ".join(SHOPS)
               + " (Torque's is only a sample). Other programs' shops need a login: say so, don't guess prices."
               + (" Failed just now (older data used where there was some): " + "; ".join(failed) if failed else ""))
    return "\n".join(out)
