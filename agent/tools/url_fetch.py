"""Fetching a page directly, for when Exa can't (agent.tools.web_search.fetch_url).

Exa only knows pages it has crawled, and failed on new, private-ish or awkward ones
(a fresh GitHub issue, a PDF behind a redirect). This fetches the URL itself and turns
HTML, PDFs and plain text into readable text.

The URL comes from the model, and so from anyone who can talk to coolton, so it must not
reach anything that isn't on the public internet: coolton's own server, its Tailscale
network, a cloud metadata endpoint. Checking the hostname first isn't enough (a name can
resolve to a public address when checked and a private one when connected, and a public
page can redirect to a private one), so the check is on the address each connection
actually reaches (_GuardedHTTPConnection), for every redirect hop.
"""

from __future__ import annotations

import codecs
import io
import ipaddress
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

MAX_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT_SECONDS = 20
USER_AGENT = "Mozilla/5.0 (compatible; coolton/1.0; +https://github.com/itzmetanjim/coolton)"


class BlockedAddress(requests.ConnectionError):
    pass


def _check_peer(sock) -> None:
    address = sock.getpeername()[0].split("%")[0]
    if not ipaddress.ip_address(address).is_global:
        sock.close()
        raise BlockedAddress(f"refusing to connect to a private or local address ({address})")


class _GuardedHTTPConnection(HTTPConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection  # type: ignore[assignment]


class _GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection  # type: ignore[assignment]


class _GuardedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _GuardedHTTPPool, "https": _GuardedHTTPSPool}


def guarded_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no proxy from the environment: it would be what's checked
    adapter = _GuardedAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers["User-Agent"] = USER_AGENT
    return session


def _check_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("only http and https links can be fetched")
    if parsed.username or parsed.password:
        raise ValueError("links with a username or password in them aren't fetched")


class _TextExtractor(HTMLParser):
    """Readable text from HTML: no scripts, styles or navigation chrome, line breaks where
    blocks end, and the page's title."""

    _SKIP = {"script", "style", "noscript", "template", "svg", "head", "nav", "footer", "form"}
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
              "section", "article", "header", "table", "ul", "ol", "dd", "dt"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title = ""
        self._skipping = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        elif tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        if tag in ("h1", "h2", "h3") and not self._skipping:
            self.parts.append("#" * int(tag[1]) + " ")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag in self._SKIP and self._skipping:
            self._skipping -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skipping:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    parser = _TextExtractor()
    parser.feed(html)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(parser.parts))
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return parser.title.strip(), text


def pdf_to_text(data: bytes, max_characters: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages, total = [], 0
    for number, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"[page {number}]\n{text}")
            total += len(text)
        if total > max_characters:
            break
    return f"({len(reader.pages)} pages)\n\n" + "\n\n".join(pages)


def fetch_directly(url: str, max_characters: int = 8000) -> str:
    """The readable text at `url`, fetched by coolton itself (public addresses only)."""
    try:
        _check_url(url)
    except ValueError as e:
        return f"Error: {e}"
    session = guarded_session()
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            response = session.get(current, timeout=TIMEOUT_SECONDS, stream=True, allow_redirects=False)
            if response.is_redirect and response.headers.get("location"):
                current = urljoin(current, response.headers["location"])
                _check_url(current)
                response.close()
                continue
            break
        else:
            return f"Error: {url} redirected more than {MAX_REDIRECTS} times."
        if response.status_code >= 400:
            return f"Error: {current} answered HTTP {response.status_code}."
        data = b""
        for chunk in response.iter_content(64 * 1024):
            data += chunk
            if len(data) > MAX_BYTES:
                return (f"Error: {current} is over {MAX_BYTES // 1024 // 1024} MB. Download it in the "
                        "sandbox instead (curl in run_linux_command).")
    except BlockedAddress as e:
        return f"Error: {e}."
    except ValueError as e:
        return f"Error: {e}"
    except requests.Timeout:
        return f"Error: {url} didn't answer within {TIMEOUT_SECONDS}s."
    except requests.RequestException as e:
        return f"Error fetching {url}: {e}"
    finally:
        session.close()

    content_type = response.headers.get("content-type") or ""
    kind = content_type.split(";")[0].strip().lower()
    # requests assumes Latin-1 for text with no charset; the web is UTF-8 by default now.
    encoding = response.encoding if "charset=" in content_type.lower() else "utf-8"
    try:
        codecs.lookup(encoding or "utf-8")
    except LookupError:  # the server names a charset that doesn't exist
        encoding = "utf-8"
    where = f"URL: {current}" + (f" (redirected from {url})" if current != url else "")
    if kind == "application/pdf" or data[:5] == b"%PDF-":
        try:
            text = pdf_to_text(data, max_characters)
        except Exception as e:
            return f"Error reading the PDF at {current}: {e}"
        return f"# PDF\n{where}\n\n{text[:max_characters]}"
    if kind in ("text/html", "application/xhtml+xml") or data.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
        title, text = html_to_text(data.decode(encoding, errors="replace"))
        if not text:
            return f"No readable text at {current} (it may need JavaScript; open it in the sandbox's browser instead)."
        return f"# {title or 'Untitled page'}\n{where}\n\n{text[:max_characters]}"
    if kind.startswith("text/") or kind in ("application/json", "application/xml") or not kind:
        return f"{where}\n\n{data.decode(encoding, errors='replace')[:max_characters]}"
    return (f"{current} is {kind or 'binary'} content, not text. Download it in the sandbox "
            "(curl in run_linux_command) to work with it.")
