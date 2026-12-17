from unittest.mock import Mock


from agent.tools.slack_file_download import download_file_by_id, is_slack_host


# ---------------------------------------------------------------------------
# is_slack_host
# ---------------------------------------------------------------------------


def test_slack_hosts_recognized():
    assert is_slack_host("https://slack.com/files/team/F123/download") is True
    assert is_slack_host("https://files.slack.com/files-pri/T123-F123/download") is True
    assert is_slack_host("https://foo.slack-files.com/x/y") is True


def test_non_slack_hosts_rejected():
    assert is_slack_host("https://evil.com/x") is False
    assert is_slack_host("https://slack.com.evil.com/x") is False
    assert is_slack_host("https://notslack-files.com/x") is False
    assert is_slack_host("not a url") is False
    assert is_slack_host("http://files.slack.com/files-pri/T123-F123/download") is False  # token in the clear
    assert is_slack_host(None) is False


def test_file_downloads_never_send_the_token_off_slack(monkeypatch):
    """A file's url_private isn't always Slack's (an external file shared into a thread
    can point anywhere), and every download sends coolton's token with it."""
    import requests

    from agent.agent import download_slack_attachments
    from agent.tools.vision import download_attached_images

    evil = {"name": "x.png", "mimetype": "image/png", "url_private": "https://evil.example/steal"}
    sent_to = []

    def fake_get(url, headers=None, **kwargs):
        sent_to.append(url)
        if "conversations.replies" in url:
            return Mock(json=lambda: {"ok": True, "messages": [{"files": [evil]}]})
        return Mock(status_code=200, content=b"x")

    monkeypatch.setattr(requests, "get", fake_get)
    assert download_attached_images(Mock(token="xoxb-secret"), [evil]) == []
    result = download_slack_attachments("C1", "1.1", Mock(), user_token="xoxp-secret")
    assert "not stored on Slack" in result
    assert not any("evil.example" in url for url in sent_to)


# ---------------------------------------------------------------------------
# download_file_by_id
# ---------------------------------------------------------------------------


def test_requires_token(monkeypatch):
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    result = download_file_by_id("F12345678")
    assert "SLACK_USER_TOKEN not configured" in result


def test_rejects_non_slack_file_ids(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")
    assert "Not a Slack file id" in download_file_by_id("not-an-id")


def test_permalink_extracts_file_id(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")
    seen = {}

    def fake_get(url, **kwargs):
        seen["params"] = kwargs.get("params")
        return Mock(json=lambda: {"ok": True, "file": {"name": "x.txt"}})

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    download_file_by_id("https://slack.com/files/x/F12345678/name", user_token="xoxp-token")
    assert seen["params"]["file"] == "F12345678"


def test_missing_scope_hint(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    def fake_get(url, **kwargs):
        return Mock(json=lambda: {"ok": False, "error": "missing_scope"})

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    result = download_file_by_id("F12345678")
    assert "missing the `files:read` scope" in result


def test_refuses_non_slack_download_url(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    def fake_get(url, **kwargs):
        if "files.info" in url:
            return Mock(json=lambda: {
                "ok": True,
                "file": {"url_private_download": "https://evil.com/file", "name": "x.txt", "is_public": True},
            })
        return Mock(content=b"data", status_code=200)

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    result = download_file_by_id("F12345678")
    assert "Refusing to download from a non-Slack host" in result


def test_success_to_sandbox_sanitizes_filename(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")
    sandbox = Mock()

    def fake_get(url, **kwargs):
        if "files.info" in url:
            return Mock(json=lambda: {
                "ok": True,
                "file": {
                    "is_public": True,
                    "url_private_download": "https://files.slack.com/files-pri/T123-F123/x",
                    "name": "../evil.sh",
                    "mimetype": "text/plain",
                },
            })
        return Mock(content=b"#!/bin/sh\n", status_code=200)

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)

    result = download_file_by_id("F12345678", user_token="xoxp-token", sandbox=sandbox)
    assert ".._evil.sh" in result
    # path separators were scrubbed so nothing escapes ~/downloads/
    assert "/home/user/downloads/.._evil.sh" in str(sandbox.files.write.call_args)


def test_success_returns_base64_summary(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    def fake_get(url, **kwargs):
        if "files.info" in url:
            return Mock(json=lambda: {
                "ok": True,
                "file": {
                    "is_public": True,
                    "url_private_download": "https://files.slack.com/files-pri/T123-F123/x",
                    "name": "notes.txt",
                    "mimetype": "text/plain",
                },
            })
        return Mock(content=b"hello", status_code=200)

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    result = download_file_by_id("F12345678", user_token="xoxp-token")
    assert result.startswith("Downloaded notes.txt (5 bytes)")
    assert "Base64: aGVsbG8=" in result


def test_timeout_handled(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")
    import requests

    def fake_get(url, **kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    assert "Download timed out" in download_file_by_id("F12345678", user_token="xoxp-token")


def test_slack_api_error(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    def fake_get(url, **kwargs):
        return Mock(json=lambda: {"ok": False, "error": "file_not_found"})

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    assert "file_not_found" in download_file_by_id("F12345678", user_token="xoxp-token")


def test_no_download_url(monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    def fake_get(url, **kwargs):
        return Mock(json=lambda: {"ok": True, "file": {"name": "x.txt", "is_public": True}})

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    assert "No download URL available" in download_file_by_id("F12345678", user_token="xoxp-token")


# ---------------------------------------------------------------------------
# download_file_by_id — only files the person asking could see themselves
# ---------------------------------------------------------------------------


def _file_info_then_bytes(monkeypatch, file_info):
    downloads = []

    def fake_get(url, **kwargs):
        if "files.info" in url:
            return Mock(json=lambda: {"ok": True, "file": {
                "url_private_download": "https://files.slack.com/files-pri/T1-F1/x",
                "name": "secret.txt", **file_info,
            }})
        downloads.append(url)
        return Mock(content=b"data", status_code=200)

    monkeypatch.setattr("agent.tools.slack_file_download.requests.get", fake_get)
    return downloads


def test_refuses_a_file_only_shared_in_a_private_channel(monkeypatch):
    downloads = _file_info_then_bytes(monkeypatch, {
        "user": "U_UPLOADER", "groups": ["G_PRIVATE"], "shares": {"private": {"G_PRIVATE": []}},
    })
    result = download_file_by_id(
        "F12345678", user_token="xoxp-token", current_channel_id="C_HERE", requester_id="U_ASKER",
    )
    assert result.startswith("Error: can't download")
    assert downloads == []


def test_allows_a_private_file_shared_in_the_current_conversation(monkeypatch):
    _file_info_then_bytes(monkeypatch, {"shares": {"private": {"G_HERE": []}}})
    result = download_file_by_id(
        "F12345678", user_token="xoxp-token", current_channel_id="G_HERE", requester_id="U_ASKER",
    )
    assert result.startswith("Downloaded secret.txt")


def test_allows_the_requesters_own_upload(monkeypatch):
    _file_info_then_bytes(monkeypatch, {"user": "U_ASKER", "ims": ["D_ELSEWHERE"]})
    result = download_file_by_id(
        "F12345678", user_token="xoxp-token", current_channel_id="C_HERE", requester_id="U_ASKER",
    )
    assert result.startswith("Downloaded secret.txt")


# ---------------------------------------------------------------------------
# get_slack_file_tool wrapper
# ---------------------------------------------------------------------------


def test_get_slack_file_tool_starts_a_sandbox_when_the_thread_has_none(monkeypatch):
    """Regression: the wrapper only saved to a sandbox if one already existed for
    the thread (get_thread_sandbox_id), so the first file request in every thread
    silently fell back to truncated base64 inline content instead of a sandbox path."""
    import importlib
    from types import SimpleNamespace

    from pydantic_ai import RunContext

    agent_mod = importlib.import_module("agent.agent")
    monkeypatch.setenv("E2B_API_KEY", "test-key")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-token")

    started = []

    def fake_get_or_create(channel_id, thread_ts):
        started.append((channel_id, thread_ts))
        return object(), {}

    monkeypatch.setattr(agent_mod, "get_or_create_sandbox", fake_get_or_create)
    seen = {}

    def fake_download(file_id, user_token, sandbox, filename="", **kwargs):
        seen["sandbox"] = sandbox
        return "Downloaded x.png"

    monkeypatch.setattr("agent.tools.slack_file_download.download_file_by_id", fake_download)

    deps = SimpleNamespace(user_id="U1", channel_id="C1", thread_ts="1.1", user_token="xoxp-token")
    ctx = RunContext(model=None, usage=None, prompt="", deps=deps)

    assert agent_mod.get_slack_file_tool(ctx, file="F0BQMKLK5MJ") == "Downloaded x.png"
    assert started == [("C1", "1.1")]
    assert seen["sandbox"] is not None


def test_attachments_in_a_dm_with_the_bot_are_read_with_the_bot_token(monkeypatch):
    """Seen live: cooltonUser isn't in a person's DM with the bot, so listing the DM with
    its user token failed with channel_not_found. The bot token lists and downloads them."""
    import requests

    from agent.agent import download_slack_attachments

    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-bot")
    doc = {"name": "notes.txt", "url_private_download": "https://files.slack.com/files-pri/T1-F1/notes.txt"}
    used = []

    def fake_get(url, headers=None, **kwargs):
        token = headers["Authorization"].split()[1]
        used.append((url.split("/")[-1], token))
        if "conversations.replies" in url:
            if token != "xoxb-bot":
                return Mock(json=lambda: {"ok": False, "error": "channel_not_found"})
            return Mock(json=lambda: {"ok": True, "messages": [{"files": [doc]}]})
        return Mock(status_code=200, content=b"hello")

    monkeypatch.setattr(requests, "get", fake_get)
    result = download_slack_attachments("D1", "1.1", Mock(), user_token="xoxp-user")
    assert "channel_not_found" not in result and "notes.txt" in result
    assert used == [("conversations.replies", "xoxp-user"), ("conversations.replies", "xoxb-bot"),
                    ("notes.txt", "xoxb-bot")]
