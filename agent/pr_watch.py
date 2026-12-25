"""Code channels follow their pull requests: CI results, reviews and comments come back
to the channel by themselves, and its pr_status moves with the PR.

A PR is followed once coolton adds a pull_request tab for it (agent.code_channel_store.
watch_pr, from agent.tools.code_channel_tools.set_view). Every POLL_INTERVAL_SECONDS
(agent.scheduler) poll_prs asks GitHub, through coolton's GitHub proxy with a token of
its own, for each PR's state, the checks on its head commit, its reviews and its
comments. Every request carries the ETag of the last answer: an unchanged resource
answers 304, which doesn't count against the rate limit of the account sandboxes share.

What happens:
- pr_status (draft, open, blocked, merged, closed) is set when it changes; with several
  PRs in a channel they're rolled up the way the code-channels skill says.
- A failing check on the head commit wakes coolton once per head commit, with the
  failing job's log tail, when coolton herself or a collaborator opened the PR. Anyone
  else's PR runs CI from their own branch, so its check names and logs are theirs to
  write: the failure is only posted in the channel.
- A review or comment wakes coolton only when its author is an owner, member or
  collaborator of the repo. On a public repo anyone can comment (or open a PR a
  channel then follows), and the woken turn can push through the proxy, so anything
  else is only listed in the channel by name and link; its text never reaches the
  model. Neither does the title of a PR a non-collaborator opened.
- When GitHub says the shared account is out of rate limit, polling pauses until it
  resets instead of spending the rest of the round on failures.
- Wakes are capped per channel per day, and need the channel's owner to be unbanned and
  under their daily budget; otherwise the news is posted without a turn. A turn already
  running in the channel gets it as a steering note instead.
- Only reviews and comments made after following began are news, and only trusted
  reviewers' "changes requested" makes the PR blocked.
- Following stops when the PR is merged or closed, after MAX_WATCH_SECONDS, when GitHub
  no longer finds it (404), when its tab is removed, or when the channel is archived
  (its store entry goes). Nothing happens in a channel tagged no-agents-as-members
  (RFC 2i).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import defaultdict
from types import SimpleNamespace
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 5 * 60
MAX_WATCH_SECONDS = 14 * 24 * 3600
DAILY_WAKES_PER_CHANNEL = 6
LOG_TAIL_BYTES = 4096
_MAX_LOG_BYTES_READ = 32 * 1024 * 1024
_TEXT_CHARS = 2000
_ITEMS_SHOWN = 10
_SEEN_IDS_KEPT = 500
PROXY_URL = os.environ.get("GH_PROXY_URL", "http://127.0.0.1:29054")
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
FAILING_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
# Where GitHub redirects a job's log download (a short-lived signed url).
_LOG_HOST_SUFFIXES = (".blob.core.windows.net", ".actions.githubusercontent.com", ".githubusercontent.com")
_STATUS_ORDER = ("blocked", "open", "draft", "merged", "closed")

_token_lock = threading.Lock()
_token = ""
_token_issued_at = 0.0
_self_login = ""
_paused_until = 0.0  # rate limit: no polling before this (time.time())


class RateLimited(Exception):
    """GitHub refused a request for rate limit; `until` is when to try again."""

    def __init__(self, until: float):
        super().__init__(f"rate limited until {until:.0f}")
        self.until = until


class Gone(Exception):
    """GitHub doesn't find the pull request (deleted, or a repo coolton can't see)."""


def _rate_limit_until(response) -> float:
    """When a rate-limited response says to try again, or 0 if it isn't one. GitHub
    answers 429, or 403 with X-RateLimit-Remaining 0 (primary) or Retry-After (secondary)."""
    headers = response.headers
    remaining, retry_after = headers.get("X-RateLimit-Remaining"), headers.get("Retry-After")
    if response.status_code not in (403, 429) or (
            response.status_code == 403 and remaining != "0" and not retry_after):
        return 0.0
    now = time.time()
    try:
        if retry_after:
            return now + max(float(retry_after), 60.0)
        reset = float(headers.get("X-RateLimit-Reset") or 0)
        return min(max(reset, now + 60.0), now + 3600.0)
    except ValueError:
        return now + POLL_INTERVAL_SECONDS


# --- GitHub, through the proxy ----------------------------------------------------

def _proxy_token() -> str:
    """A proxy token for the poller itself, replaced before the proxy expires it."""
    global _token, _token_issued_at
    from agent.github_proxy_client import TOKEN_REFRESH_AFTER_SECONDS, issue_sandbox_token, revoke_sandbox_token

    with _token_lock:
        if _token and time.time() - _token_issued_at < TOKEN_REFRESH_AFTER_SECONDS:
            return _token
        old, _token = _token, issue_sandbox_token("pr-watch")
        _token_issued_at = time.time()
        token = _token
    if old:
        revoke_sandbox_token(old)
    return token


def _forget_token(token: str) -> None:
    """The proxy refused `token` (it restarted without it, or expired it early): the next
    poll gets a new one instead of failing until TOKEN_REFRESH_AFTER_SECONDS."""
    global _token
    with _token_lock:
        if _token == token:
            _token = ""


def _get(path: str, token: str, etag: str = "") -> requests.Response:
    from agent.github_proxy_client import PUBLIC_PROXY_HOST

    # The proxy maps the GHE-style /api/v3 path on its public host name to api.github.com.
    headers = {"Host": PUBLIC_PROXY_HOST, "Authorization": f"token {token}",
               "Accept": "application/vnd.github+json", "User-Agent": "coolton-pr-watch"}
    if etag:
        headers["If-None-Match"] = etag
    return requests.get(f"{PROXY_URL}/api/v3{path}", headers=headers, timeout=20, allow_redirects=False)


def _login(token: str) -> str:
    """The GitHub account coolton works as, whose own comments are skipped."""
    global _self_login
    if not _self_login:
        response = _get("/user", token)
        until = _rate_limit_until(response)
        if until:
            raise RateLimited(until)
        response.raise_for_status()
        _self_login = response.json().get("login") or ""
        if not _self_login:
            raise RuntimeError("GitHub didn't say which account the proxy uses")
    return _self_login


def _log_tail(repo: str, job_id, token: str) -> str:
    """The last LOG_TAIL_BYTES of a GitHub Actions job's log, or "" if it can't be had."""
    try:
        response = _get(f"/repos/{repo}/actions/jobs/{job_id}/logs", token)
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location") or ""
            parsed = urlparse(location)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not host.endswith(_LOG_HOST_SUFFIXES):
                logger.warning("PR watch: not following a log redirect to %s", host or "?")
                return ""
            response = requests.get(location, timeout=30, stream=True, allow_redirects=False)
        with response:
            if response.status_code != 200:
                return ""
            tail, read = b"", 0
            for chunk in response.iter_content(65536):
                read += len(chunk)
                tail = (tail + chunk)[-LOG_TAIL_BYTES:]
                if read > _MAX_LOG_BYTES_READ:
                    break
        return tail.decode("utf-8", errors="replace")
    except Exception:
        logger.warning("PR watch: couldn't fetch the log of job %s in %s", job_id, repo, exc_info=True)
        return ""


# --- one pull request ---------------------------------------------------------------

def _status(pr: dict) -> str:
    if pr.get("state") == "closed":
        return "merged" if pr.get("merged") else "closed"
    if not pr.get("state"):
        return ""
    if pr.get("failing") or pr.get("changes_requested") or pr.get("mergeable_state") == "dirty":
        return "blocked"
    return "draft" if pr.get("draft") else "open"


def _rollup(statuses) -> str:
    present = set(statuses)
    return next((s for s in _STATUS_ORDER if s in present), "")


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _clip(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= _TEXT_CHARS else text[:_TEXT_CHARS] + " [...]"


def _poll_one(channel_id: str, owner_id: str, key: str, pr: dict, token: str) -> str:
    """Poll one followed PR, save what changed, and tell the channel about anything new.
    Returns the PR's status for the channel's rollup ("" once it's no longer followed)."""
    from agent.code_channel_store import unwatch_pr, update_pr

    if time.time() - pr.get("started_at", time.time()) > MAX_WATCH_SECONDS:
        logger.info("PR watch: %s in %s followed for 14 days; stopping", key, channel_id)
        unwatch_pr(channel_id, key)
        return ""
    repo, number = pr["repo"], pr["number"]
    etags, fresh = pr.get("etags") or {}, {}

    def fetch(path: str):
        """The resource's JSON, or None when it's unchanged since the last poll (304)."""
        response = _get(path, token, etags.get(path, ""))
        if response.status_code == 304:
            fresh[path] = etags[path]
            return None
        until = _rate_limit_until(response)
        if until:
            raise RateLimited(until)
        if response.status_code in (401, 403) and "X-GitHub-Request-Id" not in response.headers:
            _forget_token(token)  # the proxy's own refusal, not GitHub's
        if response.status_code in (404, 410) and path == pr_path:
            raise Gone(path)
        if response.status_code != 200:
            # A 301 (renamed repo) or other answer isn't the resource; reading it as one
            # would set pr_status from an error body.
            raise RuntimeError(f"GitHub answered {response.status_code} for {path}")
        if response.headers.get("ETag"):
            fresh[path] = response.headers["ETag"]
        return response.json()

    pr_path = f"/repos/{repo}/pulls/{number}"
    try:
        data = fetch(pr_path)
    except Gone:
        logger.info("PR watch: GitHub doesn't find %s any more; %s stops following it", key, channel_id)
        unwatch_pr(channel_id, key)
        return ""
    me = _login(token)
    if data is not None:
        author = (data.get("user") or {}).get("login") or ""
        pr.update(state=data.get("state") or "", merged=bool(data.get("merged")), draft=bool(data.get("draft")),
                  mergeable_state=data.get("mergeable_state") or "", title=data.get("title") or "",
                  head_sha=(data.get("head") or {}).get("sha") or "", author=author,
                  # Whether the PR's own text (title, CI names and logs) may reach the model.
                  author_trusted=bool(author) and (
                      author == me or (data.get("author_association") or "NONE") in TRUSTED_ASSOCIATIONS))
    if pr.get("state") == "closed":
        status = _status(pr)
        unwatch_pr(channel_id, key)
        return status

    sha = pr.get("head_sha") or ""
    if pr.get("checks_sha") != sha:
        pr.update(checks_sha=sha, failing=[])
    if sha:
        checks = fetch(f"/repos/{repo}/commits/{sha}/check-runs?per_page=100")
        if checks is not None:
            pr["failing"] = [{"id": c.get("id"), "name": c.get("name") or "check", "url": c.get("html_url") or "",
                              "actions": (c.get("app") or {}).get("slug") == "github-actions"}
                             for c in checks.get("check_runs") or [] if c.get("conclusion") in FAILING_CONCLUSIONS]

    # What was already there when the PR started being followed isn't news. GitHub's
    # timestamps are ISO 8601 in UTC, so they compare as strings.
    followed_since = _iso(pr.get("started_at") or time.time())
    trusted, untrusted = [], []
    seen_reviews = set(pr.get("seen_review_ids") or [])
    reviews = fetch(f"/repos/{repo}/pulls/{number}/reviews?per_page=100")
    if reviews is not None:
        latest = {}
        for review in reviews:
            # Anyone can request changes on a public repo; only collaborators' reviews block.
            if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and _is_trusted(review):
                latest[(review.get("user") or {}).get("login")] = review["state"]
        pr["changes_requested"] = "CHANGES_REQUESTED" in latest.values()
        for review in reviews:
            # A pending review (only ever coolton's own) isn't marked seen: it's news once submitted.
            if review.get("id") in seen_reviews or review.get("state") == "PENDING":
                continue
            seen_reviews.add(review.get("id"))
            if (review.get("submitted_at") or "") >= followed_since:
                _sort(review, "review", pr, me, trusted, untrusted)
        pr["seen_review_ids"] = sorted(i for i in seen_reviews if i is not None)[-_SEEN_IDS_KEPT:]

    seen_comments = set(pr.get("seen_comment_ids") or [])
    since = pr.get("comments_since") or followed_since
    comments = fetch(f"/repos/{repo}/issues/{number}/comments?since={since}&per_page=100")
    if comments is not None:
        for comment in comments:
            pr["comments_since"] = max(pr.get("comments_since") or since, comment.get("updated_at") or since)
            if comment.get("id") in seen_comments:
                continue
            seen_comments.add(comment.get("id"))
            # `since` is about updates: an older comment edited now comes back too.
            if (comment.get("created_at") or "") >= followed_since:
                _sort(comment, "comment", pr, me, trusted, untrusted)
        pr["seen_comment_ids"] = sorted(i for i in seen_comments if i is not None)[-_SEEN_IDS_KEPT:]

    failing_news = bool(pr.get("failing")) and pr.get("woke_for_sha") != sha
    if failing_news:
        pr["woke_for_sha"] = sha
    pr["etags"] = fresh
    status = _status(pr)
    pr["pr_status"] = status
    update_pr(channel_id, key, pr)
    if failing_news or trusted or untrusted:
        _tell(channel_id, owner_id, key, pr, token, failing_news, trusted, untrusted)
    return status


def _is_trusted(item: dict) -> bool:
    """Whether a review's or comment's author is an owner, member or collaborator of the
    repo: the only people whose words may reach the model. Writing the PR isn't enough: a
    channel can follow a stranger's PR on a public repo."""
    return (item.get("author_association") or "NONE") in TRUSTED_ASSOCIATIONS


def _sort(item: dict, kind: str, pr: dict, me: str, trusted: list, untrusted: list) -> None:
    """File a new review or comment as one whose text may reach the model, or not."""
    login = (item.get("user") or {}).get("login") or ""
    if not login or login == me:
        return
    entry = {"kind": kind, "login": login, "association": item.get("author_association") or "NONE",
             "url": item.get("html_url") or pr.get("url"), "state": item.get("state") or "",
             "body": item.get("body") or ""}
    (trusted if _is_trusted(item) else untrusted).append(entry)


def _slack_text(text: str) -> str:
    """Text from GitHub, safe inside a Slack message (no <!channel>, no fake links)."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --- telling the channel ----------------------------------------------------------

def _tell(channel_id: str, owner_id: str, key: str, pr: dict, token: str,
          failing_news: bool, trusted: list, untrusted: list) -> None:
    from agent.ban_store import is_banned

    if owner_id and is_banned(owner_id):
        logger.info("PR watch: %s's owner is banned; not telling %s", key, channel_id)
        return
    link = f"<{pr.get('url')}|{key}>"
    untrusted_line = ""
    if untrusted:
        names = ", ".join(f"<{u['url']}|{_slack_text(u['login'])}>" for u in untrusted[:_ITEMS_SHOWN])
        more = f" and {len(untrusted) - _ITEMS_SHOWN} more" if len(untrusted) > _ITEMS_SHOWN else ""
        untrusted_line = (f"\nalso new on {link} from people who aren't collaborators on the repo, which coolton "
                          f"doesn't read on her own: {names}{more}")
    if failing_news and not pr.get("author_trusted"):
        # Someone else's PR runs CI from their branch: its check names and logs are theirs to write.
        names = ", ".join(f"`{_slack_text(f['name'])}`" for f in (pr.get("failing") or [])[:8])
        untrusted_line = (f"\n:x: CI failed on {link} ({names}). It was opened by someone who isn't a collaborator "
                          f"on the repo, so coolton doesn't read its logs on her own; mention her to."
                          f"{untrusted_line}")
        failing_news = False
    if not failing_news and not trusted:
        _post(channel_id, untrusted_line.strip())
        return

    failing = (pr.get("failing") or [])[:8] if failing_news else []
    headline = []
    if failing:
        names = ", ".join(f"`{_slack_text(f['name'])}`" for f in failing)
        headline.append(f":x: CI failed on {link} ({names})")
    if trusted:
        who = ", ".join(dict.fromkeys(_slack_text(i["login"]) for i in trusted))
        headline.append(f":speech_balloon: new on {link} from {who}")
    news = "\n".join(headline)

    from agent.active_runs import is_run_active
    from agent.code_channel_store import CODE_CHANNEL_THREAD_TS, take_pr_wake

    if is_run_active(channel_id, CODE_CHANNEL_THREAD_TS):
        from agent.steering_store import queue_steering_message

        queue_steering_message(channel_id, CODE_CHANNEL_THREAD_TS, _prompt(pr, token, failing, trusted),
                               user_id="", message_ts="", owner_id=owner_id)
        if untrusted_line:
            _post(channel_id, untrusted_line.strip())
        return
    why_not = _wake_refusal(owner_id) or (
        "" if take_pr_wake(channel_id, DAILY_WAKES_PER_CHANNEL)
        else f"this channel already had {DAILY_WAKES_PER_CHANNEL} automatic wake-ups today")
    if why_not:
        _post(channel_id, f"{news}\n_coolton isn't picking this up on her own ({why_not}); mention her to._"
                          f"{untrusted_line}")
        return
    from agent.background_jobs_poller import AUTOMATED_USER_ID, _dispatch_wake, _wake_executor

    banner = f"{news}\n_coolton is looking into it_{untrusted_line}"
    _wake_executor.submit(_dispatch_wake, channel_id, CODE_CHANNEL_THREAD_TS, AUTOMATED_USER_ID, banner,
                          _prompt(pr, token, failing, trusted), owner_id=owner_id)


def _prompt(pr: dict, token: str, failing: list, trusted: list) -> str:
    """The note coolton gets: failing checks with a job's log tail, and collaborators'
    reviews and comments. Only built once she'll get it (the log costs a request)."""
    # The title is the PR author's text: only shown when coolton or a collaborator opened it.
    title = f" (\"{pr.get('title', '')}\")" if pr.get("author_trusted") and pr.get("title") else ""
    parts = [f"[SYSTEM: automatic update on {pr.get('url')}{title}, the pull request this "
             "code channel follows. Nobody here sent this.]"]
    if failing:
        parts.append(f"Checks failed on the head commit `{(pr.get('head_sha') or '')[:7]}`: "
                     + ", ".join(f"`{f['name']}` ({f['url']})" for f in failing))
        job = next((f for f in failing if f.get("actions") and f.get("id")), None)
        tail = _log_tail(pr["repo"], job["id"], token) if job else ""
        if tail:
            parts.append(f"The end of the `{job['name']}` job's log:\n```\n{tail}\n```")
    for item in trusted[:_ITEMS_SHOWN]:
        what = item["kind"]
        if item["kind"] == "review" and item["state"]:
            what += f" ({item['state'].lower().replace('_', ' ')})"
        parts.append(f"New {what} from {item['login']} ({item['association'].lower()}), {item['url']}:\n"
                     f"{_clip(item['body']) or '(no text; see the link for inline comments)'}")
    if len(trusted) > _ITEMS_SHOWN:
        parts.append(f"...and {len(trusted) - _ITEMS_SHOWN} more on the PR itself.")
    parts.append("Look into it: fix what's yours to fix and push, or say in the channel what's going on. Checks, "
                 "reviews and comments on this PR reach you by themselves, so don't poll for them with wait_tool.")
    return "\n\n".join(parts)


def _wake_refusal(owner_id: str) -> str:
    """Why the channel's owner can't pay for an automatic turn now, or ""."""
    from agent.usage_budget import OverBudget, check_turn

    if not owner_id:  # nobody's budget to charge it to
        return "this channel has no owner on record"
    try:
        check_turn(SimpleNamespace(on_behalf_of=owner_id, user_id=""))
    except OverBudget:
        return "the channel owner's daily budget is used up"
    return ""


def _post(channel_id: str, text: str) -> None:
    if not text:
        return
    from slack_sdk import WebClient

    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        return
    try:
        # No unfurls: a GitHub link would otherwise grow a preview of the PR on every note.
        WebClient(token=token).chat_postMessage(channel=channel_id, text=text, unfurl_links=False, unfurl_media=False)
    except Exception:
        logger.exception("PR watch: couldn't post in %s", channel_id)


# --- the scheduled job ------------------------------------------------------------

def poll_prs() -> None:
    """Poll every followed pull request once (agent.scheduler, every POLL_INTERVAL_SECONDS)."""
    global _paused_until
    from agent.code_channel_store import pr_rollup, save_pr_rollup, watched_prs
    from agent.rfc_tags import member_error

    if time.time() < _paused_until:
        return
    by_channel: dict[str, list] = defaultdict(list)
    for channel_id, owner_id, key, pr in watched_prs():
        by_channel[channel_id].append((owner_id, key, pr))
    if not by_channel:
        return
    try:
        token = _proxy_token()
    except Exception:
        logger.exception("PR watch: couldn't get a GitHub proxy token")
        return
    for channel_id, prs in by_channel.items():
        if member_error(channel_id):  # RFC 2i no-agents-as-members: coolton takes no action there
            continue
        after = []
        for owner_id, key, pr in prs:
            try:
                after.append(_poll_one(channel_id, owner_id, key, pr, token))
            except RateLimited as limited:
                # Every further request would fail the same way and dig the hole deeper
                # for the sandboxes sharing the account.
                _paused_until = limited.until
                logger.warning("PR watch: GitHub rate limit; pausing for %.0f s",
                               limited.until - time.time())
                return
            except Exception:
                logger.exception("PR watch: polling %s for %s failed", key, channel_id)
                after.append(pr.get("pr_status") or "")
        status = _rollup(after)
        # Compared with what was last set here, not with the PRs' previous statuses, so a
        # setProperties call that failed is tried again next time.
        if status and status != pr_rollup(channel_id):
            from agent.tools.code_channel_tools import set_pr_status

            result = set_pr_status(channel_id, status)
            if result.startswith("Error"):
                logger.warning("PR watch: couldn't set pr_status in %s: %s", channel_id, result)
            else:
                save_pr_rollup(channel_id, status)
