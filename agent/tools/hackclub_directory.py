"""What Hack Club's public services know about a Slack user, for get_user_tool.

- Hackatime answers its public stats by Slack id, so someone's coding time is one request
  away (coolton otherwise searched for look-alike usernames to find their account).
- Hack Club Auth's public check says whether someone's identity is verified, which YSWS
  questions ("am I eligible", "why wasn't my project approved") keep coming down to.

Both are keyless, public, and asked with a short timeout in parallel; a failure only
leaves its line out.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import requests

logger = logging.getLogger(__name__)

HACKATIME_URL = "https://hackatime.hackclub.com/api/v1/users"
HCA_CHECK_URL = "https://auth.hackclub.com/api/external/check"
TIMEOUT_SECONDS = 5
_TOP = 5

_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="hc-directory")


def _get_json(url: str, params: dict | None = None):
    response = requests.get(url, params=params, timeout=TIMEOUT_SECONDS)
    return response.json() if response.ok else None  # 404: no account for that Slack id


def _hours(seconds) -> str:
    return f"{seconds / 3600:.1f}h" if isinstance(seconds, (int, float)) else "?"


def _hackatime_params(since: str, until: str, project: str) -> dict:
    params = {"features": "projects,languages"}
    if since:
        params["start_date"] = since
    if until:
        params["end_date"] = f"{until}T23:59:59Z"  # a bare date would leave that day out
    if project:
        params["filter_by_project"] = project
    return params


def hackatime_lines(data: dict, trust, since: str = "", until: str = "", project: str = "") -> list[str]:
    """Lines about a Hackatime account, from its stats `data` and trust_factor answer."""
    if not isinstance(data, dict) or not data.get("username"):
        return []

    def top(items):
        names = [f"{i['name']} ({i.get('text') or _hours(i.get('total_seconds'))})"
                 for i in (items or []) if isinstance(i, dict) and i.get("name") and i["name"] != "Other"]
        return ", ".join(names[:_TOP])

    scope = []
    if since or until:
        scope.append(f"{since or 'the start'} to {until or 'today'}")
    if project:
        scope.append(f"project {project}")
    total = data.get("human_readable_total") or _hours(data.get("total_seconds"))
    lines = [f"Hackatime: {data['username']}, {total} coded" + (f" ({'; '.join(scope)})" if scope else " (all time)")]
    if since and isinstance(data.get("total_seconds"), (int, float)):
        try:
            end = date.fromisoformat(until) if until else date.today()
            days = max(1, (end - date.fromisoformat(since)).days + 1)
            lines.append(f"Hackatime daily average: {_hours(data['total_seconds'] / days)} over {days} days")
        except ValueError:
            pass
    if data.get("streak"):
        lines.append(f"Hackatime streak: {data['streak']} days")
    if top(data.get("projects")):
        lines.append(f"Hackatime projects: {top(data.get('projects'))}")
    if top(data.get("languages")):
        lines.append(f"Hackatime languages: {top(data.get('languages'))}")
    level = trust.get("trust_level") if isinstance(trust, dict) else None
    if level:
        lines.append(f"Hackatime trust level: {level}")
    if data.get("is_coding_activity_visible") is False:
        lines.append("Hackatime: their coding activity is set to private")
    return lines


def directory_lines(slack_id: str, since: str = "", until: str = "", project: str = "") -> list[str]:
    """Hackatime and verification lines for a person: three requests, in parallel."""
    futures = {
        "stats": _executor.submit(_get_json, f"{HACKATIME_URL}/{slack_id}/stats",
                                  _hackatime_params(since, until, project)),
        "trust": _executor.submit(_get_json, f"{HACKATIME_URL}/{slack_id}/trust_factor"),
        "hca": _executor.submit(_get_json, HCA_CHECK_URL, {"slack_id": slack_id}),
    }
    answers = {}
    for key, future in futures.items():
        try:
            answers[key] = future.result(timeout=TIMEOUT_SECONDS * 2)
        except Exception:
            logger.info("Hack Club directory lookup (%s) failed for %s", key, slack_id, exc_info=True)
            answers[key] = None
    lines = hackatime_lines((answers["stats"] or {}).get("data") or {}, answers["trust"], since, until, project)
    result = (answers["hca"] or {}).get("result") if isinstance(answers["hca"], dict) else None
    if isinstance(result, str) and result:
        lines.append(f"Hack Club identity verification: {result}")
    return lines
