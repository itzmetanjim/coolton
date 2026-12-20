"""agent.tools.url_fetch and fetch_url's fallback: pages Exa can't get, fetched directly,
never from a private or local address."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from agent.tools import url_fetch, web_search


@pytest.fixture
def local_server():
    """A real server on 127.0.0.1: exactly the kind of address that must be refused."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"internal secrets")

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()


def test_a_local_address_is_refused_at_connect_time(local_server):
    base, hits = local_server
    result = url_fetch.fetch_directly(f"{base}/admin")
    assert result.startswith("Error") and "private or local address" in result
    assert hits == []  # refused before any request was sent


def test_a_name_that_resolves_locally_is_refused_too(local_server):
    base, hits = local_server
    port = base.rsplit(":", 1)[1]
    result = url_fetch.fetch_directly(f"http://localhost:{port}/")
    assert "private or local address" in result and hits == []


def test_a_redirect_into_a_private_address_is_refused(local_server, monkeypatch):
    base, hits = local_server

    class FakeResponse:
        is_redirect = True
        headers = {"location": f"{base}/metadata"}
        status_code = 302

        def close(self):
            pass

    real_get = url_fetch.requests.Session.get
    calls = []

    def fake_get(self, url, **kwargs):
        calls.append(url)
        if len(calls) == 1:  # the public page, answering with a redirect
            return FakeResponse()
        return real_get(self, url, **kwargs)

    monkeypatch.setattr(url_fetch.requests.Session, "get", fake_get)
    result = url_fetch.fetch_directly("https://example.com/r")
    assert "private or local address" in result and hits == []


def test_only_web_links_without_credentials():
    assert url_fetch.fetch_directly("file:///etc/passwd").startswith("Error")
    assert url_fetch.fetch_directly("https://user:pw@example.com/").startswith("Error")


def test_html_becomes_readable_text():
    title, text = url_fetch.html_to_text(
        "<html><head><title>The Title</title><style>p{}</style></head><body><nav>menu</nav>"
        "<h1>Heading</h1><p>First &amp; para.</p><script>evil()</script><p>Second</p></body></html>")
    assert title == "The Title"
    assert text == "# Heading\n\nFirst & para.\n\nSecond"


def test_pdf_text_is_extracted():
    from pypdf import PdfWriter

    import io
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    assert url_fetch.pdf_to_text(buf.getvalue(), 1000).startswith("(1 pages)")


def test_a_charset_that_doesnt_exist_is_read_as_utf8(monkeypatch):
    """`charset=404` raised LookupError out of the tool: the provider loop read the "404"
    in it as the model's own error and marked providers dead for everyone."""
    class Response:
        status_code = 200
        headers = {"content-type": "text/plain; charset=404"}
        encoding = "404"
        is_redirect = False
        url = "https://example.com/x"

        def iter_content(self, chunk_size):
            yield "héllo".encode()

        def close(self):
            pass

    monkeypatch.setattr(url_fetch.requests.Session, "get", lambda self, url, **kw: Response())
    assert url_fetch.fetch_directly("https://example.com/x", 100).endswith("héllo")


def test_fetch_url_uses_exa_first_and_falls_back_to_a_direct_fetch(monkeypatch):
    monkeypatch.setattr(web_search, "_fetch_with_exa", lambda url, n: "No content found at x")
    with patch.object(url_fetch, "fetch_directly", return_value="# Page\nURL: x\n\nhello") as direct:
        assert web_search.fetch_url("https://example.com/new", 100) == "# Page\nURL: x\n\nhello"
    direct.assert_called_once()

    monkeypatch.setattr(web_search, "_fetch_with_exa", lambda url, n: "# From Exa\n\ntext")
    with patch.object(url_fetch, "fetch_directly") as direct:
        assert web_search.fetch_url("https://example.com/known", 100).startswith("# From Exa")
    direct.assert_not_called()


def test_exa_is_asked_to_crawl_pages_it_doesnt_have(monkeypatch):
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {"results": [{"title": "T", "text": "body"}]}

    def fake_post(url, json, headers, timeout):
        sent.update(json)
        return Response()

    monkeypatch.setenv(web_search.EXA_API_KEY_ENV, "k-test")
    monkeypatch.setattr(web_search.requests, "post", fake_post)
    assert web_search.fetch_url("https://example.com/a").startswith("# T")
    assert sent["livecrawl"] == "fallback"
