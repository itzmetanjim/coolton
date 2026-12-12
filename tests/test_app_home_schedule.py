"""App Home: reminders and scheduled tasks with their buttons."""

from listeners.views.app_home_builder import build_app_home_view


def _actions(view):
    found = []
    for block in view["blocks"]:
        for element in block.get("elements", []) + ([block["accessory"]] if "accessory" in block else []):
            if isinstance(element, dict) and element.get("action_id"):
                found.append((element["action_id"], element.get("value")))
    return found


def test_each_reminder_and_task_gets_its_buttons():
    view = build_app_home_view(
        reminders=[{"id": "r1", "text": "stretch", "due_at": 1_800_000_000}],
        scheduled_tasks=[
            {"id": "t1", "prompt": "standup", "cron": "0 9 * * *", "timezone": "UTC", "paused": False,
             "next_run_at": 1_800_000_000, "channel_id": "C1"},
            {"id": "t2", "prompt": "digest", "cron": "0 18 * * 5", "timezone": "UTC", "paused": True,
             "next_run_at": None, "channel_id": "C1"},
        ],
    )
    actions = _actions(view)
    assert ("reminder_cancel", "r1") in actions
    assert ("sched_task_pause", "t1") in actions and ("sched_task_delete", "t1") in actions
    assert ("sched_task_resume", "t2") in actions


def test_nothing_scheduled_says_how_to_start():
    view = build_app_home_view()
    text = " ".join(b.get("text", {}).get("text", "") for b in view["blocks"] if b.get("type") == "section")
    assert "No pending reminders" in text and "No scheduled tasks" in text
