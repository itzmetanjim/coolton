"""agent.tools.hackclub_directory: Hackatime stats and verification in a profile lookup."""

from types import SimpleNamespace

from agent.tools import hackclub_directory as hd

STATS = {"data": {
    "username": "orpheus", "human_readable_total": "120h 5m", "total_seconds": 432300, "streak": 12,
    "is_coding_activity_visible": True,
    "projects": [{"name": "coolton", "text": "80h"}, {"name": "Other", "text": "1h"}, {"name": "site", "text": "40h"}],
    "languages": [{"name": "Python", "text": "90h"}],
}}


def _fake_get(answers, seen=None):
    def get(url, params=None, timeout=None):
        if seen is not None:
            seen.append((url, params))
        for fragment, body in answers.items():
            if fragment in url:
                return SimpleNamespace(ok=body is not None, json=lambda body=body: body)
        return SimpleNamespace(ok=False, json=lambda: None)
    return get


def test_hackatime_and_verification_lines(monkeypatch):
    monkeypatch.setattr(hd.requests, "get", _fake_get({
        "/stats": STATS, "/trust_factor": {"trust_level": "green"}, "auth.hackclub.com": {"result": "verified_eligible"}}))
    lines = hd.directory_lines("U1")
    assert lines == [
        "Hackatime: orpheus, 120h 5m coded (all time)",
        "Hackatime streak: 12 days",
        "Hackatime projects: coolton (80h), site (40h)",
        "Hackatime languages: Python (90h)",
        "Hackatime trust level: green",
        "Hack Club identity verification: verified_eligible",
    ]


def test_a_date_range_is_asked_for_and_averaged(monkeypatch):
    seen = []
    monkeypatch.setattr(hd.requests, "get", _fake_get({"/stats": STATS}, seen))
    lines = hd.directory_lines("U1", since="2026-12-01", until="2026-12-10", project="coolton")
    stats_params = next(p for url, p in seen if url.endswith("/stats"))
    assert stats_params["start_date"] == "2026-12-01"
    assert stats_params["end_date"] == "2026-12-10T23:59:59Z"
    assert stats_params["filter_by_project"] == "coolton"
    assert "(2026-12-01 to 2026-12-10; project coolton)" in lines[0]
    assert "Hackatime daily average: 12.0h over 10 days" in lines


def test_no_account_and_unreachable_services_leave_nothing(monkeypatch):
    monkeypatch.setattr(hd.requests, "get", _fake_get({"/stats": None, "auth.hackclub.com": {"result": ""}}))
    assert hd.directory_lines("U1") == []

    def boom(*a, **k):
        raise hd.requests.Timeout("slow")
    monkeypatch.setattr(hd.requests, "get", boom)
    assert hd.directory_lines("U1") == []
