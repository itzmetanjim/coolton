#!/usr/bin/env python3
"""coolton GitHub proxy.

A tiny standalone HTTP forward proxy that lets the sandbox talk to GitHub as the
coolton-agent user WITHOUT the real PAT ever leaving this host.

How it works (no CA, no MITM, no CONNECT):
  * It listens on localhost:29054. Caddy terminates TLS for ghproxy.tanjim.org and
    reverse-proxies plain HTTP to it, so the sandbox connects directly to
    https://ghproxy.tanjim.org (over normal HTTPS) - no proxy env, no CONNECT.
  * The sandbox authenticates with a short-lived *sandbox token* (never the real PAT).
    gh sends `Authorization: Bearer <sandbox_token>`; git sends
    `Authorization: Basic <anything>:<sandbox_token>`.
  * If the presented token is in the allowlist, the proxy rewrites it to the real
    PAT (`Authorization: Basic <PAT>`) and forwards the request to github.com,
    mapping ghproxy.tanjim.org hostnames back to github.com.
  * Unknown and expired tokens get 403. Tokens last TOKEN_TTL_SECONDS and survive a
    restart of this proxy (TOKENS_FILE).

Run:
    python3 github_proxy.py
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import unquote, urlparse, urlunparse

import requests
from urllib3.util import parse_url

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("github_proxy")

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 29054
# Admin endpoint (localhost only) for the agent to issue/revoke per-sandbox tokens.
ADMIN_PORT = 29055
# code-mode tool proxy (runs in the coolton app process) for /agent_tools/* calls.
TOOL_PROXY_PORT = int(os.environ.get("COOLTON_TOOL_PROXY_PORT", "29057"))  # as agent/tool_proxy.py
PROXY_HOST_SUFFIX = "ghproxy.tanjim.org"
GITHUB_TOKEN = os.environ.get("COOLTON_GH_TOKEN", "")
# Authenticates admin calls (issuing/revoking sandbox tokens). Its own secret, never the
# GitHub token: GH_PROXY_ADMIN_TOKEN if set, else a random one start_proxy() keeps in
# ADMIN_TOKEN_FILE, which coolton reads too (agent.github_proxy_client). Empty until
# then, and an empty one authorizes nothing.
ADMIN_TOKEN = ""
ADMIN_TOKEN_FILE = Path(__file__).resolve().parent / ".gh_proxy_admin_token"
# Sandbox tokens stop working this long after they're issued; coolton issues a fresh
# one well before then (agent.sandbox_helpers). They're kept in TOKENS_FILE, so a
# restart of this proxy doesn't cut every sandbox off.
TOKEN_TTL_SECONDS = 24 * 3600
TOKENS_FILE = Path(__file__).resolve().parent / ".gh_proxy_tokens.json"


def _write_private(path: Path, text: str) -> None:
    """Write `path` atomically, readable by this user only."""
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load_admin_token() -> str:
    token = os.environ.get("GH_PROXY_ADMIN_TOKEN", "")
    if token:
        return token
    try:
        token = ADMIN_TOKEN_FILE.read_text().strip()
    except OSError:
        token = ""
    if not token:
        import secrets

        token = secrets.token_urlsafe(32)
        _write_private(ADMIN_TOKEN_FILE, token)
    return token


def _real_auth(upstream: str) -> str:
    # git smart-HTTP endpoints (github.com, uploads.github.com) require HTTP Basic auth
    # with the PAT as the password; the REST/GraphQL API accepts "token <PAT>" (what gh
    # sends). Use Basic for git, token form for the API.
    if "api.github.com" in upstream or "uploads.github.com" in upstream:
        return "token " + GITHUB_TOKEN
    return "Basic " + base64.b64encode(f"{GITHUB_TOKEN}:".encode()).decode()


def translate_ghe_to_github(url: str, ghe_hostname: str = PROXY_HOST_SUFFIX) -> str:
    """Translate a GitHub Enterprise (ghproxy.tanjim.org) URL to its github.com equivalent.

    gh treats a custom GH_HOST as GitHub Enterprise and emits GHE-style URLs:
    REST under /api/v3, GraphQL at /api/graphql, and git/UI on the bare host. This maps
    all of those (plus raw/gist/pages/upload variants) back to the public github.com
    endpoints. See the shared reference implementation for the full matrix.
    """
    if url.startswith(f"git@{ghe_hostname}:"):
        return url.replace(f"git@{ghe_hostname}:", "git@github.com:")

    parsed = urlparse(url)
    if parsed.scheme == "ssh" and parsed.netloc == f"git@{ghe_hostname}":
        return url.replace(f"git@{ghe_hostname}", "git@github.com")

    netloc = parsed.netloc.lower()
    path = parsed.path
    host_only = netloc.split(":")[0]

    # Case A: GitHub Pages subdomain (pages.host -> [owner].github.io)
    if host_only == f"pages.{ghe_hostname}":
        parts = [p for p in path.split("/") if p]
        if parts:
            owner = parts[0]
            new_netloc = f"{owner}.github.io"
            new_path = "/" + "/".join(parts[1:])
        else:
            new_netloc, new_path = "github.io", path

    # Case B: GitHub Pages subpath (host/pages/owner -> [owner].github.io)
    elif host_only == ghe_hostname and path.startswith("/pages/"):
        parts = [p for p in path.split("/") if p][1:]
        if parts:
            owner = parts[0]
            new_netloc = f"{owner}.github.io"
            new_path = "/" + "/".join(parts[1:])
        else:
            new_netloc, new_path = "github.io", "/"

    # Case C: Raw subdomain (raw.host -> raw.githubusercontent.com)
    elif host_only == f"raw.{ghe_hostname}":
        new_netloc, new_path = "raw.githubusercontent.com", path

    # Case D: Gist subdomain (gist.host -> gist.github.com)
    elif host_only == f"gist.{ghe_hostname}":
        new_netloc, new_path = "gist.github.com", path

    # Case E: Standard host endpoints
    elif host_only == ghe_hostname:
        if path.startswith("/api/v3/uploads"):
            new_netloc = "uploads.github.com"
            new_path = path.replace("/api/v3/uploads", "", 1)
        elif path.startswith("/api/v3/"):
            new_netloc = "api.github.com"
            new_path = path.replace("/api/v3", "", 1)
        elif path == "/api/v3":
            new_netloc, new_path = "api.github.com", "/"
        elif path.startswith("/api/graphql"):
            new_netloc = "api.github.com"
            new_path = path.replace("/api/graphql", "/graphql", 1)
        elif re.match(r"^/[^/]+/[^/]+/raw/", path):
            new_netloc = "raw.githubusercontent.com"
            new_path = re.sub(r"^/([^/]+)/([^/]+)/raw/(.+)$", r"/\1/\2/\3", path)
        else:
            new_netloc, new_path = "github.com", path

    else:
        return url

    if new_path.startswith("//"):
        new_path = "/" + new_path.lstrip("/")

    return urlunparse(parsed._replace(netloc=new_netloc, path=new_path))


def _rewrite_url(host: str, path: str) -> str:
    """Build the full upstream github.com URL for an incoming proxy request."""
    return translate_ghe_to_github(f"https://{host}{path}")


# Upstream hosts the proxy is allowed to forward to. Everything else is denied so a
# compromised sandbox cannot turn the proxy into an open relay and exfiltrate the PAT.
_ALLOWED_UPSTREAM_HOSTS = (
    "github.com",
    "api.github.com",
    "uploads.github.com",
    "raw.githubusercontent.com",
    "gist.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "media.githubusercontent.com",
    "camo.githubusercontent.com",
    "avatars.githubusercontent.com",
    "*.githubusercontent.com",
    "github.io",
    "*.github.io",
)


_HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def _upstream_host(url: str) -> str | None:
    """The host `requests` will actually connect to for `url`, or None if it's
    ambiguous. The allowlist check has to agree with the HTTP client: urllib's
    urlparse and urllib3's parse_url (what requests uses) split some URLs
    differently — `https://evil.example\\.githubusercontent.com/` is
    "*.githubusercontent.com" to urlparse but "evil.example" to urllib3, which
    would forward the real PAT to evil.example. So: both parsers must agree, the
    host must be a plain DNS name, and there must be no userinfo."""
    try:
        std = urlparse(url)
        u3 = parse_url(url)
    except ValueError:
        return None
    std_host = (std.hostname or "").lower()
    if not std_host or std_host != (u3.host or "").lower() or u3.auth or std.username or std.password:
        return None
    if not _HOSTNAME_RE.match(std_host):
        return None
    return std_host


def _is_allowed_upstream(url: str) -> bool:
    host = _upstream_host(url)
    if host is None:
        return False
    if host in _ALLOWED_UPSTREAM_HOSTS:
        return True
    for suffix in ("githubusercontent.com", "github.io"):
        if host.endswith("." + suffix):
            return True
    return False


def _needs_auth(url: str) -> bool:
    """False for GitHub Pages hosts (github.io / *.github.io) — unlike every other
    allowed upstream, which is fixed GitHub-operated infrastructure, github.io is
    literally any GitHub user's own free static site: an attacker can stand one up
    trivially. Attaching the real PAT to a request there — even one only reachable
    via a spoofed Host header on an incoming request, not real DNS — would hand it
    straight to whoever controls that page. Pages content is always public and
    never needs authentication anyway, so no functionality is lost by withholding
    it. Every other allowed host keeps the existing authenticated behavior (e.g.
    raw.githubusercontent.com fetches from private repos still need it)."""
    host = _upstream_host(url)
    return host is not None and host != "github.io" and not host.endswith(".github.io")


# Sandboxed code gets the coolton-agent account's GitHub access through this
# proxy — including anything untrusted running in the sandbox (a cloned repo's
# scripts, an npm postinstall, a prompt-injected command). Normal work (clone,
# push, PRs, issues, comments, releases) goes through; the few account- or
# repo-level actions that are destructive, hand out persistent access, or
# expose private code are refused here instead of being forwarded.
_REPO = r"/repos/[^/]+/[^/]+"
_FORBIDDEN_API_RULES = (
    # (methods, path regex, reason)
    ({"DELETE"}, rf"^{_REPO}/?$", "deleting a repository"),
    ({"POST"}, rf"^{_REPO}/transfer/?$", "transferring a repository"),
    ({"PUT", "PATCH", "DELETE"}, rf"^{_REPO}/collaborators(/.*)?$", "changing repository collaborators"),
    ({"POST", "PUT", "PATCH", "DELETE"}, rf"^{_REPO}/keys(/.*)?$", "managing deploy keys"),
    ({"POST", "PUT", "PATCH", "DELETE"}, rf"^({_REPO}|/orgs/[^/]+)/hooks(/.*)?$", "managing webhooks"),
    ({"POST", "PUT", "PATCH", "DELETE"}, rf"^({_REPO}|/orgs/[^/]+)/(actions|dependabot|codespaces)/(secrets|variables)(/.*)?$", "managing secrets"),
    ({"POST", "PUT", "PATCH", "DELETE"}, rf"^{_REPO}/(branches/[^/]+/protection|rulesets)(/.*)?$", "changing branch protection"),
    ({"PATCH", "DELETE"}, r"^/orgs/[^/]+/?$", "changing an organization"),
    ({"PUT", "POST", "PATCH", "DELETE"}, r"^/orgs/[^/]+/(members|memberships|outside_collaborators|invitations|teams/[^/]+/memberships)(/.*)?$", "changing organization membership"),
    ({"PATCH"}, r"^/user/?$", "editing the coolton-agent account"),
    ({"POST", "PUT", "PATCH", "DELETE"}, r"^/user/(keys|gpg_keys|ssh_signing_keys|emails|social_accounts)(/.*)?$", "changing the coolton-agent account's keys or emails"),
    (None, r"^/(authorizations|applications)(/.*)?$", "managing OAuth tokens"),
)

# GraphQL mutations with the same effect as the REST rules above.
_FORBIDDEN_GRAPHQL_RE = re.compile(
    r"\b(deleteRepository|transferRepository|archiveRepository|updateRepositoryVisibility"
    r"|deleteBranchProtectionRule|updateBranchProtectionRule|createBranchProtectionRule"
    r"|deleteRepositoryRuleset|updateRepositoryRuleset|createRepositoryRuleset"
    r"|removeOutsideCollaborator|updateEnterprise\w*|deleteEnvironment)\b"
)

# PATCH /repos/{owner}/{repo} fields that make a private repo public or archive it.
_FORBIDDEN_REPO_FIELDS = ("private", "visibility", "archived")


def _forbidden_reason(method: str, upstream: str, body: bytes | None) -> str | None:
    """Why this API call is refused, or None if it may go through."""
    parsed = urlparse(upstream)
    # requests resolves "." and ".." segments before it sends the request, so
    # /repos/o/x/../r would be checked as one path and reach GitHub as another.
    # Nothing legitimate sends them, on any host.
    if any(seg in (".", "..") for seg in unquote(parsed.path).replace("\\", "/").split("/")):
        return "a path with . or .. segments"
    if parsed.netloc.split(":")[0].lower() != "api.github.com":
        return None
    # Match the path the way GitHub routes it: percent-decoded (%2F is a slash), repeated
    # slashes collapsed, any case. Otherwise /REPOS/o/r or /repos/o/r%2Fcollaborators
    # slips past the rules.
    path = re.sub(r"/{2,}", "/", unquote(parsed.path))
    method = method.upper()
    for methods, pattern, reason in _FORBIDDEN_API_RULES:
        if (methods is None or method in methods) and re.match(pattern, path, re.IGNORECASE):
            return reason
    if method == "PATCH" and re.match(rf"^{_REPO}/?$", path, re.IGNORECASE) and body:
        try:
            fields = json.loads(body)
        except ValueError:
            return "changing repository settings with an unparseable body"
        if isinstance(fields, dict) and any(k in fields for k in _FORBIDDEN_REPO_FIELDS):
            return "changing a repository's visibility or archiving it"
    if method == "POST" and path.rstrip("/").lower() == "/graphql" and body:
        # The query as GitHub reads it, after JSON decoding: in the raw body a mutation's
        # name can be hidden with escapes ("\u0061rchiveRepository").
        raw = body.decode("utf-8", errors="replace")
        texts = [raw]
        try:
            decoded = json.loads(raw)
        except ValueError:
            decoded = None
        for item in decoded if isinstance(decoded, list) else [decoded]:
            if isinstance(item, dict):
                texts.append(json.dumps(item, ensure_ascii=False))
                texts.extend(v for v in item.values() if isinstance(v, str))
        for text in texts:
            match = _FORBIDDEN_GRAPHQL_RE.search(text)
            if match:
                return f"the {match.group(1)} GraphQL mutation"
    return None


class _Allowlist:
    """Authorized sandbox tokens, each until its expiry (None: never)."""

    def __init__(self):
        self._expiry: dict[str, float | None] = {}
        self._lock = threading.Lock()

    def add(self, tok: str, ttl: float | None = TOKEN_TTL_SECONDS):
        if tok:
            with self._lock:
                self._expiry[tok] = None if ttl is None else time.time() + ttl

    def remove(self, tok: str):
        with self._lock:
            self._expiry.pop(tok, None)

    def __contains__(self, tok: str) -> bool:
        with self._lock:
            if tok not in self._expiry:
                return False
            expires = self._expiry[tok]
            if expires is not None and time.time() >= expires:
                del self._expiry[tok]
                return False
            return True

    def save(self, path: Path) -> None:
        """Persist the expiring tokens (not GH_PROXY_TOKEN's, which comes from the env)."""
        now = time.time()
        with self._lock:
            live = {t: e for t, e in self._expiry.items() if e is not None and e > now}
        _write_private(path, json.dumps(live))

    def load(self, path: Path) -> None:
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            return
        now = time.time()
        with self._lock:
            for tok, expires in (saved.items() if isinstance(saved, dict) else []):
                if isinstance(tok, str) and isinstance(expires, (int, float)) and expires > now:
                    self._expiry[tok] = float(expires)


allowlist = _Allowlist()
# A long-lived test token may be supplied via GH_PROXY_TOKEN (handy for manual testing);
# the agent issues expiring per-sandbox tokens at runtime via the admin HTTP endpoint.
# If GH_PROXY_TOKEN is set it is always authorized.
_test_token = os.environ.get("GH_PROXY_TOKEN", "")
if _test_token:
    allowlist.add(_test_token, ttl=None)


class _AdminHandler(BaseHTTPRequestHandler):
    """localhost-only admin API for issuing/revoking per-sandbox tokens.

    POST /tokens   {token: "..."}   -> authorize a sandbox token
    DELETE /tokens  {token: "..."}  -> revoke a sandbox token
    GET  /health                -> {"ok": true}
    Authenticated with `Authorization: Bearer <GH_PROXY_ADMIN_TOKEN>`.
    """

    protocol_version = "HTTP/1.1"

    def _admin_ok(self) -> bool:
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer ") and ADMIN_TOKEN:
            return hmac.compare_digest(h[7:].strip(), ADMIN_TOKEN)
        return False

    def _send_json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return {}

    def do_GET(self):
        if self.path == "/health" and self._admin_ok():
            self._send_json(200, {"ok": True})
        else:
            self._send_json(403, {"error": "forbidden"})

    def do_POST(self):
        if self.path != "/tokens" or not self._admin_ok():
            self._send_json(403, {"error": "forbidden"})
            return
        tok = (self._read_json() or {}).get("token", "")
        if not tok:
            self._send_json(400, {"error": "missing token"})
            return
        allowlist.add(tok)
        allowlist.save(TOKENS_FILE)
        self._send_json(200, {"ok": True, "ttl_seconds": TOKEN_TTL_SECONDS})

    def do_DELETE(self):
        if self.path != "/tokens" or not self._admin_ok():
            self._send_json(403, {"error": "forbidden"})
            return
        tok = (self._read_json() or {}).get("token", "")
        if tok:
            allowlist.remove(tok)
            allowlist.save(TOKENS_FILE)
        self._send_json(200, {"ok": True})

    def log_message(self, *a): pass


def _extract_token(headers: dict) -> str | None:
    """Return the sandbox token from the request, or None if not authorized.

    Handles the ways clients send it:
      * gh (github.com):   Authorization: Bearer <tok>
      * gh (custom host):  Authorization: token <tok>   (GH_ENTERPRISE_TOKEN)
      * git (basic auth):  Authorization: Basic <user>:<tok>
    """
    auth = headers.get("Proxy-Authorization") or headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip() or None
    if auth.startswith("token ") or auth.startswith("Token "):
        return auth.split(" ", 1)[1].strip() or None
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode(errors="ignore")
        except Exception:
            return None
        # git form is "user:token"; take the password part after the last colon
        return decoded.split(":", 1)[-1].strip() or None
    return None


# Request bodies are held in memory to check (_forbidden_reason) and forward, so their
# size is capped, raw and after un-gzipping: otherwise code in a sandbox could exhaust
# the server's memory with one huge body or a small gzip bomb. Plenty for pushing an
# ordinary repo.
MAX_BODY_BYTES = 100 * 1024 * 1024


class _BodyError(Exception):
    """A request body that can't be accepted; `code` is the HTTP status to answer."""

    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def _gunzip_capped(data: bytes) -> bytes:
    """Un-gzip `data` (every gzip member in it), refusing more than MAX_BODY_BYTES of
    output with _BodyError(413) and a corrupt or truncated stream with _BodyError(400)."""
    out = bytearray()
    while data:
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out += decompressor.decompress(data, MAX_BODY_BYTES + 1 - len(out))
        except zlib.error:
            raise _BodyError(400) from None
        if len(out) > MAX_BODY_BYTES:
            raise _BodyError(413)
        if not decompressor.eof:
            raise _BodyError(400)
        data = decompressor.unused_data
    return bytes(out)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _deny(self, code=403, challenge=False):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        if challenge:
            # git sends an anonymous probe first; respond 401 (not 403) with a Basic
            # challenge so git retries using its credential helper.
            self.send_header("WWW-Authenticate", 'Basic realm="GitHub"')
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"forbidden")
        self.close_connection = True

    def _forward_to_tools(self):
        """Forward an /agent_tools/* request to the local code-mode tool proxy.

        The token was already validated against the allowlist above. The tool proxy
        additionally checks the sandbox registration and per-tool allowlist, and executes
        the tool with that thread's AgentDeps.
        """
        try:
            body = self._read_body()
        except _BodyError as e:
            self._deny(e.code)
            return
        upstream = f"http://127.0.0.1:{TOOL_PROXY_PORT}{self.path}"
        fwd = {
            "Authorization": self.headers.get("Authorization", ""),
            "Content-Type": self.headers.get("Content-Type", "application/json"),
        }
        try:
            req = requests.request(self.command, upstream, data=body, headers=fwd, timeout=320)
        except Exception as e:
            logger.warning("tool proxy unreachable: %s", e)
            payload = json.dumps({"ok": False, "error": f"tool proxy unavailable: {e}"}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        self.send_response(req.status_code)
        self.send_header("Content-Type", req.headers.get("Content-Type", "application/json"))
        self.send_header("Content-Length", str(len(req.content)))
        self.end_headers()
        self.wfile.write(req.content)
        self.close_connection = True

    def _read_body(self) -> bytes | None:
        """The request body, whether sent with Content-Length or chunked (git sends a
        large push chunked). Raises _BodyError past MAX_BODY_BYTES or when malformed."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks, total = [], 0
            while True:
                try:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                except ValueError:
                    raise _BodyError(400) from None
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    break
                total += size
                if size < 0 or total > MAX_BODY_BYTES:
                    raise _BodyError(413)
                chunks.append(self.rfile.read(size))
                self.rfile.readline()  # the CRLF after each chunk
            return b"".join(chunks) or None
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            raise _BodyError(400) from None
        if length < 0 or length > MAX_BODY_BYTES:
            raise _BodyError(413)
        return self.rfile.read(length) if length else None

    def _forward(self):
        tok = _extract_token(self.headers)
        if tok is None:
            # No credential presented (e.g. git's first anonymous probe). Challenge so
            # the client retries with auth instead of failing outright.
            self._deny(401, challenge=True)
            return
        if tok not in allowlist:
            # Never log the presented token itself — it's exactly the kind of
            # value someone mistakenly pastes in full (a real PAT, an admin
            # token), and this fires on every rejected credential. A short
            # hash is enough to correlate repeated denials in the journal
            # without ever writing out anything secret-shaped.
            tok_fingerprint = hashlib.sha256(tok.encode()).hexdigest()[:12]
            logger.warning("deny: tok_sha256_prefix=%s in_allowlist=False", tok_fingerprint)
            self._deny(403)
            return

        # code-mode: sandboxed code calls coolton's own tools via /agent_tools/*. Route
        # those to the in-app tool proxy (localhost:TOOL_PROXY_PORT) instead of github.com.
        if self.path == "/agent_tools" or self.path.startswith("/agent_tools/"):
            self._forward_to_tools()
            return

        target = self.path
        if target.startswith("http://") or target.startswith("https://"):
            parsed = urlparse(target)
            host = parsed.netloc
        else:
            host = self.headers.get("Host", "")
            parsed = None

        # gh treats GH_HOST as GitHub Enterprise, so its URLs are GHE-formatted
        # (/api/v3, /api/graphql, bare host for git/UI). Translate back to github.com.
        upstream = _rewrite_url(host.split(":")[0], self.path)

        if not _is_allowed_upstream(upstream):
            logger.warning("deny: non-github upstream %r", upstream)
            self._deny(502)
            return

        # git gzips larger requests (Content-Encoding: gzip). Check the decoded body, so a
        # gzipped forbidden call can't slip past _forbidden_reason, and forward the
        # original bytes with their encoding. Any other encoding can't be checked: refuse it.
        encoding = (self.headers.get("Content-Encoding") or "").strip().lower()
        try:
            body = self._read_body() if self.command in ("POST", "PUT", "PATCH", "DELETE") else None
            inspected = _gunzip_capped(body) if body and encoding in ("gzip", "x-gzip") else body
        except _BodyError as e:
            logger.warning("deny: request body refused (%s)", e.code)
            self._deny(e.code)
            return
        if body and encoding not in ("", "identity", "gzip", "x-gzip"):
            logger.warning("deny: unsupported request Content-Encoding %r", encoding)
            self._deny(415)
            return

        forbidden = _forbidden_reason(self.command, upstream, inspected)
        if forbidden:
            logger.warning("deny: %s %s (%s)", self.command, upstream, forbidden)
            payload = json.dumps({"message": f"Blocked by coolton's GitHub proxy: {forbidden} is not allowed from the sandbox."}).encode()
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return

        fwd = {
            "User-Agent": self.headers.get("User-Agent", "coolton-sandbox"),
            "Accept": self.headers.get("Accept", "*/*"),
        }
        if _needs_auth(upstream):
            fwd["Authorization"] = _real_auth(upstream)
        if "Content-Type" in self.headers:
            fwd["Content-Type"] = self.headers["Content-Type"]
        if body and encoding:
            fwd["Content-Encoding"] = self.headers["Content-Encoding"]
        if "Git-Protocol" in self.headers:  # git's protocol v2 handshake
            fwd["Git-Protocol"] = self.headers["Git-Protocol"]
        # Conditional requests: GitHub answers an unchanged resource with a 304 that doesn't
        # count against the account's rate limit (agent.pr_watch polls this way).
        for header in ("If-None-Match", "If-Modified-Since"):
            if header in self.headers:
                fwd[header] = self.headers[header]

        try:
            req = requests.request(
                self.command, upstream, data=body, headers=fwd,
                stream=True, timeout=120, allow_redirects=False,
            )
        except Exception as e:
            logger.warning("upstream error: %s", e)
            self.send_response(502)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return

        self.send_response(req.status_code)
        self.send_header("Connection", "close")
        for k, v in req.headers.items():
            if k.lower() in ("transfer-encoding", "connection", "content-encoding"):
                continue
            self.send_header(k, v)
        self.end_headers()
        try:
            for chunk in req.iter_content(65536):
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except Exception as e:
            logger.warning("stream error: %s", e)
        finally:
            req.close()
            try:
                self.wfile.flush()
                self.connection.shutdown(1)
            except Exception:
                pass
            self.close_connection = True

    def do_GET(self): self._forward()
    def do_POST(self): self._forward()
    def do_PUT(self): self._forward()
    def do_PATCH(self): self._forward()
    def do_DELETE(self): self._forward()
    def do_HEAD(self): self._forward()
    def log_message(self, *a): pass


_server = None


def start_proxy(host=LISTEN_HOST, port=LISTEN_PORT):
    global _server, ADMIN_TOKEN
    if _server is not None:
        return _server
    if not GITHUB_TOKEN:
        raise RuntimeError("COOLTON_GH_TOKEN not set")
    ADMIN_TOKEN = _load_admin_token()
    allowlist.load(TOKENS_FILE)

    class _S(ThreadingMixIn, HTTPServer):
        daemon_threads = True
    _server = _S((host, port), _Handler)
    t = threading.Thread(target=_server.serve_forever, daemon=True)
    t.start()
    logger.info("github_proxy listening on %s:%s", host, port)

    class _A(ThreadingMixIn, HTTPServer):
        daemon_threads = True
    _admin = _A(("127.0.0.1", ADMIN_PORT), _AdminHandler)
    ta = threading.Thread(target=_admin.serve_forever, daemon=True)
    ta.start()
    logger.info("github_proxy admin listening on 127.0.0.1:%s", ADMIN_PORT)
    return _server


def stop_proxy():
    global _server
    if _server:
        _server.shutdown()
        _server = None


if __name__ == "__main__":
    start_proxy()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop_proxy()
