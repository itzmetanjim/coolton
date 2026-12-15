"""Keeping the public feature guide canvas in sync (agent.feature_guide_canvas), against a
fake Slack that remembers the canvas it was given."""
import json
import threading

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

from agent import feature_guide, feature_guide_canvas as fgc


def _error(error: str, headers=None) -> SlackApiError:
    response = SlackResponse(client=None, http_verb="POST", api_url="", req_args={},
                             data={"ok": False, "error": error}, headers=headers or {}, status_code=400)
    return SlackApiError(error, response)


class FakeSlack:
    """canvases.* and auth.test the way Slack answers them: section lookups find the `##`
    headers of the canvas's current Markdown, and each write gets new section ids."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.canvases: dict[str, str] = {}
        self.version = 0
        self.fail: dict[str, list[Exception]] = {}

    def api_call(self, method, json=None):
        params = json or {}
        self.calls.append((method, params))
        queued = self.fail.get(method)
        if queued:
            raise queued.pop(0)
        data: dict = {"ok": True}
        if method == "auth.test":
            data["team_id"] = "E09V59WQY1E"  # an org-wide install answers with the enterprise id
        elif method == "canvases.create":
            canvas_id = f"F{len(self.canvases) + 1:03d}"
            self.canvases[canvas_id] = params["document_content"]["markdown"]
            self.version += 1
            data["canvas_id"] = canvas_id
        elif method == "canvases.edit":
            if params["canvas_id"] not in self.canvases:
                raise _error("canvas_not_found")
            self.canvases[params["canvas_id"]] = params["changes"][0]["document_content"]["markdown"]
            self.version += 1
        elif method == "canvases.sections.lookup":
            text = params["criteria"]["contains_text"]
            headers = [line[3:] for line in self.canvases[params["canvas_id"]].splitlines() if line.startswith("## ")]
            data["sections"] = [{"id": f"temp:C:v{self.version}-{i}"} for i, h in enumerate(headers) if text in h]
        return type("Response", (), {"data": data})()

    def files_info(self, file):
        self.calls.append(("files.info", {"file": file}))
        return {"file": {"permalink": f"https://hackclub.enterprise.slack.com/docs/T0266FRGM/{file}"}}

    def methods(self):
        return [m for m, _ in self.calls]


@pytest.fixture
def slack():
    return FakeSlack()


def _sync(slack, **kwargs):
    return fgc.sync(slack, sleep=lambda seconds: None, **kwargs)


def _state():
    with open(fgc.STATE_FILE) as f:
        return json.load(f)


def test_first_sync_creates_shares_and_links_every_section(slack, monkeypatch):
    monkeypatch.setenv("COOLTON_GUIDE_CHANNEL_ID", "CGUIDE")
    assert fgc.section_url("fork") == ""  # nothing to link to before the canvas exists

    assert _sync(slack) == "synced"

    assert slack.canvases == {"F001": feature_guide.render_canvas()}
    create = next(p for m, p in slack.calls if m == "canvases.create")
    assert create["title"] == feature_guide.CANVAS_TITLE
    share = next(p for m, p in slack.calls if m == "canvases.access.set")
    assert share == {"canvas_id": "F001", "access_level": "read", "channel_ids": ["CGUIDE"]}
    state = _state()
    assert state["hash"] == feature_guide.canvas_hash() and state["shared_with"] == "CGUIDE"
    assert set(state["sections"]) == {f.id for f in feature_guide.FEATURES}
    fork_index = [f.title for f in feature_guide.FEATURES].index("Forking a thread (!fork)")
    assert fgc.section_url("fork") == (
        f"https://hackclub.enterprise.slack.com/docs/T0266FRGM/F001#temp:C:v1-{fork_index}")


def test_an_unchanged_guide_makes_no_slack_calls(slack):
    _sync(slack)
    slack.calls.clear()
    assert _sync(slack) == "already up to date"
    assert slack.calls == []


def test_a_changed_guide_replaces_the_same_canvas_and_finds_the_new_section_ids(slack, monkeypatch):
    _sync(slack)
    old_sections = _state()["sections"]
    monkeypatch.setattr(fgc, "_last_started", 0.0)
    monkeypatch.setattr(feature_guide, "render_canvas", lambda: "intro\n# Stuff\n## Talking to coolton\nnew words\n")
    slack.calls.clear()

    result = _sync(slack)

    assert "canvases.create" not in slack.methods() and "canvases.access.set" not in slack.methods()
    assert slack.canvases["F001"].endswith("new words\n")
    state = _state()
    assert state["sections"]["talk-to-coolton"] != old_sections["talk-to-coolton"]
    assert "fork" not in state["sections"] and "weren't found" in result
    assert fgc.section_url("fork") == "https://hackclub.enterprise.slack.com/docs/T0266FRGM/F001"


def test_a_deleted_canvas_is_created_again(slack, monkeypatch):
    _sync(slack)
    slack.canvases.clear()
    monkeypatch.setattr(fgc, "_last_started", 0.0)
    _sync(slack, force=True)
    assert _state()["canvas_id"] == "F001" and slack.methods().count("canvases.create") == 2


def test_a_failure_after_creating_reuses_that_canvas_next_time(slack, monkeypatch):
    slack.fail["canvases.sections.lookup"] = [RuntimeError("network")] * len(feature_guide.FEATURES)
    _sync(slack)
    assert _state()["hash"] == feature_guide.canvas_hash()  # it still finished, with no sections
    slack.fail["canvases.edit"] = [_error("internal_error")]
    monkeypatch.setattr(fgc, "_last_started", 0.0)
    with pytest.raises(SlackApiError):
        _sync(slack, force=True)
    monkeypatch.setattr(fgc, "_last_started", 0.0)
    _sync(slack, force=True)
    assert slack.methods().count("canvases.create") == 1


def test_a_rate_limited_call_waits_out_retry_after_once(slack, monkeypatch):
    waited = []
    monkeypatch.setattr(fgc.time, "sleep", waited.append)
    slack.fail["canvases.create"] = [_error("ratelimited", {"Retry-After": "7"})]
    assert _sync(slack) == "synced"
    assert waited == [7]
    slack2 = FakeSlack()
    slack2.fail["canvases.create"] = [_error("ratelimited", {"Retry-After": "1"}), _error("ratelimited", {"Retry-After": "1"})]
    monkeypatch.setattr(fgc, "_last_started", 0.0)
    monkeypatch.setattr(fgc, "STATE_FILE", fgc.STATE_FILE + ".2")
    with pytest.raises(SlackApiError):
        _sync(slack2)


def test_section_lookups_are_spaced_out(slack):
    pauses = []
    fgc.sync(slack, sleep=pauses.append)
    assert pauses == [fgc.LOOKUP_SPACING_SECONDS] * (len(feature_guide.FEATURES) - 1)


def test_forced_resyncs_are_rate_limited(slack, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(fgc.time, "monotonic", lambda: clock[0])
    _sync(slack)
    assert "try again" in _sync(slack, force=True)
    clock[0] += fgc.MIN_SYNC_INTERVAL + 1
    assert _sync(slack, force=True) == "synced"


def test_a_background_sync_never_raises_and_reports_the_error(monkeypatch):
    class Broken:
        def api_call(self, method, json=None):
            raise _error("not_authed")

    results = []
    thread = fgc.start_background_sync(Broken(), on_done=results.append)
    thread.join(5)
    assert results == ["failed: not_authed"]
    assert isinstance(thread, threading.Thread) and thread.daemon


def test_the_guide_channel_defaults_to_the_policy_channel(monkeypatch):
    from agent.policy_consent import POLICY_CHANNEL_ID

    monkeypatch.delenv("COOLTON_GUIDE_CHANNEL_ID", raising=False)
    assert fgc.guide_channel_id() == POLICY_CHANNEL_ID
