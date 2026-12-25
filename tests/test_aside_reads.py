"""Asides (`##`, `;;`, `aside ##`), `!btw` questions and, in channels tagged
no-agent-reads + no-agent-thread-subscriptions, messages that don't mention coolton stay
out of what the thread tools read: summaries, thread lists and attachment downloads."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import rfc_tags

BOT = "UBOT"


class Resp:
    def __init__(self, payload=None, content=b"x"):
        self._payload = payload
        self.status_code = 200
        self.content = content

    def json(self):
        return self._payload


THREAD = {"ok": True, "messages": [
    {"ts": "1.0", "user": "U1", "text": "planning the launch"},
    {"ts": "1.1", "user": "U2", "text": "## don't tell the bot, launch is March 3",
     "files": [{"name": "aside.pdf", "url_private_download": "https://files.slack.com/files-pri/T-F1/aside.pdf"}]},
    {"ts": "1.2", "user": "U3", "text": ";; also secret",
     "files": [{"name": "semi.pdf", "url_private_download": "https://files.slack.com/files-pri/T-F2/semi.pdf"}]},
    {"ts": "1.3", "user": "U4", "text": f"<@{BOT}> !btw what's our runway",
     "files": [{"name": "btw.pdf", "url_private_download": "https://files.slack.com/files-pri/T-F3/btw.pdf"}]},
    {"ts": "1.4", "user": "U1", "text": "here's the plan",
     "files": [{"name": "plan.pdf", "url_private_download": "https://files.slack.com/files-pri/T-F4/plan.pdf"}]},
    {"ts": "1.5", "user": "U1", "text": f"<@{BOT}> summarize this thread",
     "files": [{"name": "asked.pdf", "url_private_download": "https://files.slack.com/files-pri/T-F5/asked.pdf"}]},
]}


@pytest.fixture(autouse=True)
def bot_id(monkeypatch):
    monkeypatch.setenv("COOLTON_BOT_ID", BOT)


def test_a_summary_never_reads_asides_or_side_questions(monkeypatch):
    import importlib

    st = importlib.import_module("agent.tools.summarize_thread")

    monkeypatch.setattr(st.requests, "get", lambda *a, **k: Resp(THREAD))
    seen = []
    monkeypatch.setattr(st, "_call_summary_model", lambda text, c="", t="": seen.append(text) or "summary")
    assert st.summarize_thread("C1", "1.0", "xoxp-test") == "summary"
    assert "planning the launch" in seen[0] and "here's the plan" in seen[0]
    for private in ("March 3", "also secret", "runway"):
        assert private not in seen[0]


def test_a_thread_list_skips_aside_parents(monkeypatch):
    import importlib

    lt = importlib.import_module("agent.tools.list_threads")

    history = {"ok": True, "messages": [
        {"ts": "2.0", "user": "U2", "text": "## salary numbers for the team", "reply_count": 3},
        {"ts": "3.0", "user": "U2", "text": "aside ## more salary", "reply_count": 1},
        {"ts": "4.0", "user": "U1", "text": "release checklist", "reply_count": 2},
    ]}
    monkeypatch.setattr(lt.requests, "get", lambda *a, **k: Resp(history))
    out = lt.list_channel_threads("C1", 10, "xoxp-test")
    assert "release checklist" in out and "salary" not in out


def download(monkeypatch, channel="C1"):
    import importlib

    agent_mod = importlib.import_module("agent.agent")

    def fake_get(url, headers=None, params=None, timeout=None):
        return Resp(THREAD) if "conversations.replies" in url else Resp(content=b"data")

    monkeypatch.setattr(agent_mod.requests, "get", fake_get)
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    sandbox = SimpleNamespace(commands=Mock(), files=Mock())
    agent_mod.download_slack_attachments(channel, "1.0", sandbox)
    return [c.args[0].rsplit("/", 1)[-1] for c in sandbox.files.write.call_args_list]


def test_attachments_of_asides_and_side_questions_are_not_downloaded(monkeypatch):
    assert download(monkeypatch) == ["plan.pdf", "asked.pdf"]


def test_a_reads_and_subscriptions_channel_only_gives_files_that_mention_coolton(monkeypatch):
    rfc_tags.TEST_CHANNELS["C9"] = {"topic": {"value": "!--no-agent-reads--! !--no-agent-thread-subscriptions--!"}}
    assert download(monkeypatch, "C9") == ["asked.pdf"]
