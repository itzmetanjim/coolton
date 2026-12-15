"""The usage tip under coolton's replies (agent.usage_tips) and its on/off setting in App
Home and the web settings."""
import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent import feature_guide, feature_guide_canvas, usage_tips, user_prefs
from agent.json_file import save_json


@pytest.fixture(autouse=True)
def isolated_inflight_store(tmp_path, monkeypatch):
    import agent.inflight_runs as inflight_runs
    monkeypatch.setattr(inflight_runs, "STORE_PATH", tmp_path / "inflight_runs.json")


def _synced(sections: dict[str, str] | None = None):
    save_json(feature_guide_canvas.STATE_FILE, {
        "canvas_id": "F0GUIDE", "team_id": "T0266FRGM", "hash": "x",
        "sections": sections if sections is not None else {f.id: f"temp:C:{f.id}" for f in feature_guide.FEATURES},
    })


def _feature_of(tip_line: str) -> feature_guide.Feature:
    return next(f for f in feature_guide.tip_features() if usage_tips._escape(f.tip) in tip_line)


def test_nobody_gets_the_same_tip_twice_in_a_row():
    rng = random.Random(4)
    seen = [usage_tips.choose("U1", rng).id for _ in range(300)]
    assert all(a != b for a, b in zip(seen, seen[1:]))
    assert len(set(seen)) > 20  # and they do vary


def test_each_person_has_their_own_last_tip(monkeypatch):
    only_two = [feature_guide.BY_ID["fork"], feature_guide.BY_ID["btw"]]
    monkeypatch.setattr(feature_guide, "tip_features", lambda: only_two)
    first_u1 = usage_tips.choose("U1").id
    first_u2 = usage_tips.choose("U2").id
    assert usage_tips.choose("U1").id != first_u1
    assert usage_tips.choose("U2").id != first_u2


def test_a_tip_links_to_its_features_canvas_section():
    _synced()
    line = usage_tips.tip_text("U1", random.Random(1))
    feature = _feature_of(line)
    assert line.startswith(":bulb: _") and line.endswith(
        f" <https://hackclub.enterprise.slack.com/docs/T0266FRGM/F0GUIDE#temp:C:{feature.id}|learn more>")


def test_before_the_canvas_exists_a_tip_has_no_link():
    line = usage_tips.tip_text("U1", random.Random(1))
    assert line and "learn more" not in line and "<http" not in line


def test_angle_brackets_in_a_tip_show_as_text(monkeypatch):
    monkeypatch.setattr(feature_guide, "tip_features", lambda: [feature_guide.BY_ID["btw"]])
    line = usage_tips.tip_text("U1")
    assert "`!btw &lt;question&gt;`" in line and "<question>" not in line


def test_turning_tips_off_stops_them_for_that_person_only():
    user_prefs.set_pref("U1", "tips", "off")
    assert usage_tips.tip_text("U1") == ""
    assert usage_tips.tip_text("U2") != ""
    user_prefs.set_pref("U1", "tips", "on")
    assert usage_tips.tip_text("U1") != ""


def test_the_tips_setting_only_takes_on_or_off():
    with pytest.raises(ValueError):
        user_prefs.set_pref("U1", "tips", "sometimes")
    assert user_prefs.tips_enabled("U1")


def test_a_broken_canvas_state_never_breaks_a_reply(monkeypatch):
    monkeypatch.setattr(feature_guide_canvas, "section_url", Mock(side_effect=OSError("disk")))
    assert usage_tips.tip_text("U1") == ""


# --- in a reply (listeners.events.turn) -------------------------------------------------

def _turn(monkeypatch, run_agent=None, **kwargs):
    import listeners.events.turn as turn
    import agent.plan_block as pb

    for name in ("send_plan_message", "finalize_plan_message", "complete_plan_message", "delete_plan_message",
                 "set_plan_error"):
        monkeypatch.setattr(pb, name, Mock(return_value=None))
    monkeypatch.setattr("agent.kevinton.spawn_kevinton", Mock())
    monkeypatch.setattr("agent.hcai_status.check_and_warn_async", Mock())
    monkeypatch.setattr("agent.background_jobs_store.has_pending_jobs", lambda ch, th: False)
    monkeypatch.setattr(turn, "conversation_store", Mock())
    monkeypatch.setattr(turn, "run_agent", run_agent or Mock(return_value=SimpleNamespace(
        output="the answer", all_messages=lambda: [])))
    say, say_stream = Mock(), Mock()
    args = dict(client=Mock(), say=say, say_stream=say_stream, logger=Mock(), channel_id="C1", thread_ts="1.1",
                message_ts="2.2", user_id="U1", user_token=None, text="hi", history=None)
    args.update(kwargs)
    turn.run_agent_turn(**args)
    stop = say_stream.return_value.stop.call_args
    blocks = [b.to_dict() for b in stop.kwargs["blocks"]] if stop else []
    return blocks, say


def _context_texts(blocks):
    return [b["elements"][0]["text"] for b in blocks if b["type"] == "context"]


def test_a_persons_reply_gets_a_tip_right_under_the_done_line(monkeypatch):
    _synced()
    blocks, _ = _turn(monkeypatch)
    texts = _context_texts(blocks)
    assert len(texts) == 1  # one line: "done in" · tip
    done, tip = texts[0].split(" · ", 1)
    assert done.startswith("_done in ") and done.endswith("s_")
    assert tip.startswith(":bulb: ") and "|learn more>" in tip
    assert blocks[-1]["type"] == "context_actions"  # the feedback buttons stay last


def test_automated_scheduled_and_quiet_turns_get_no_tip(monkeypatch):
    for kwargs in ({"user_id": "AUTOMATED", "on_behalf_of": "U1"},  # a background job or trigger waking it
                   {"scheduled_task_id": "t1"},
                   {"scheduled_task_id": "t1", "quiet": True},
                   {"tips": False}):
        blocks, _ = _turn(monkeypatch, **kwargs)
        assert ":bulb:" not in " ".join(_context_texts(blocks)), kwargs


def test_a_person_who_turned_tips_off_gets_none(monkeypatch):
    user_prefs.set_pref("U1", "tips", "off")
    blocks, _ = _turn(monkeypatch)
    texts = _context_texts(blocks)
    assert len(texts) == 1 and texts[0].startswith("_done in ") and ":bulb:" not in texts[0]


def test_an_error_reply_has_no_tip(monkeypatch):
    blocks, say = _turn(monkeypatch, run_agent=Mock(side_effect=RuntimeError("boom")))
    assert blocks == []
    assert ":bulb:" not in say.call_args.kwargs["text"]


# --- the setting --------------------------------------------------------------------------

def _select(view, action_id):
    return next(b["accessory"] for b in view["blocks"]
                if b.get("accessory", {}).get("action_id") == action_id)


def test_app_home_shows_the_tips_setting_and_the_guide_link():
    from listeners.views.app_home_builder import build_app_home_view

    assert _select(build_app_home_view(), "tips_select")["initial_option"]["value"] == "on"
    assert _select(build_app_home_view(tips=False), "tips_select")["initial_option"]["value"] == "off"
    intro = build_app_home_view(guide_url="https://example.slack.com/docs/T1/F1")["blocks"][3]["text"]["text"]
    assert "<https://example.slack.com/docs/T1/F1|Everything coolton can do>" in intro
    assert "Everything coolton can do" not in build_app_home_view()["blocks"][3]["text"]["text"]


def test_app_home_passes_the_persons_setting_and_the_synced_guide(monkeypatch):
    from listeners.events.app_home_opened import handle_app_home_opened

    _synced()
    user_prefs.set_pref("U123", "tips", "off")
    client = Mock()
    handle_app_home_opened(client=client, context=SimpleNamespace(user_id="U123", user_token=None),
                           event={"tab": "home"}, logger=Mock())
    view = client.views_publish.call_args.kwargs["view"]
    assert _select(view, "tips_select")["initial_option"]["value"] == "off"
    assert "docs/T0266FRGM/F0GUIDE|Everything coolton can do" in view["blocks"][3]["text"]["text"]


def test_the_app_home_select_saves_the_setting():
    from listeners.actions.prefs_actions import handle_tips_select

    ack = Mock()
    handle_tips_select(ack, {"actions": [{"selected_option": {"value": "off"}}]}, SimpleNamespace(user_id="U9"))
    ack.assert_called_once()
    assert not user_prefs.tips_enabled("U9")


def test_web_settings_read_and_change_tips_without_touching_the_trace_style(monkeypatch):
    from web import settings

    monkeypatch.setattr(settings, "require_slack_id", lambda request: "U5")
    user_prefs.set_pref("U5", "trace_style", "compact")
    assert settings.get_settings(Mock())["tips"] is True
    settings.set_prefs(settings.PrefsBody(tips=False), Mock())
    got = settings.get_settings(Mock())
    assert got["tips"] is False and got["trace_style"] == "compact"
    settings.set_prefs(settings.PrefsBody(trace_style="detailed"), Mock())
    assert settings.get_settings(Mock())["tips"] is False


def test_only_an_admin_can_resync_the_guide(monkeypatch):
    from listeners.actions import prefs_actions

    started = []
    monkeypatch.setattr(feature_guide_canvas, "start_background_sync",
                        lambda client, force, on_done: started.append((force, on_done)))
    client = Mock()
    prefs_actions.handle_feature_guide_resync(Mock(), {}, client, SimpleNamespace(user_id="U_SOMEONE"))
    assert started == []
    prefs_actions.handle_feature_guide_resync(Mock(), {}, client, SimpleNamespace(user_id="UADMIN1"))
    assert [force for force, _ in started] == [True]
    started[0][1]("synced")
    client.chat_postMessage.assert_called_once_with(channel="UADMIN1", text="feature guide resync: synced")


def test_the_resync_button_is_admin_only():
    from listeners.views.app_home_builder import build_app_home_view

    def buttons(view):
        return [e["action_id"] for b in view["blocks"] if b["type"] == "actions" for e in b["elements"]]

    assert "feature_guide_resync" not in buttons(build_app_home_view())
    assert "feature_guide_resync" in buttons(build_app_home_view(is_admin=True))


def test_help_links_the_guide_once_it_exists():
    from listeners.commands import help_text

    assert "the coolton guide" not in help_text()
    _synced()
    assert "<https://hackclub.enterprise.slack.com/docs/T0266FRGM/F0GUIDE|the coolton guide>" in help_text()
