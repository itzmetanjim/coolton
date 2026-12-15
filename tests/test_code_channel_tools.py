"""agent.tools.code_channel_tools and the code channels app's listeners: coolton's tabs,
context bar, canvas, commands and archiving in a code channel, and how people's commands,
button presses and stop clicks there reach her."""
import json
from unittest.mock import Mock

import pytest

from agent import thread_status
from agent.tools import code_channel_tools as tools
from listeners import code_channel_app


@pytest.fixture
def slack(monkeypatch):
    """Records code channel API calls; `responses` maps a method to what it returns."""
    calls, responses = [], {}

    def call(method, **params):
        calls.append((method, params))
        return responses.get(method, {"ok": True})

    canvases, views = {}, {}
    monkeypatch.setattr(tools, "call", call)
    monkeypatch.setattr(tools, "is_code_channel", lambda c: c == "CCODE")
    monkeypatch.setattr(tools, "canvas_views", lambda c: dict(canvases))
    monkeypatch.setattr(tools, "remember_canvas_view",
                        lambda c, key, canvas_id, view_id, name="": canvases.update({key: {"canvas_id": canvas_id, "view_id": view_id}}))
    monkeypatch.setattr(tools, "stored_views", lambda c: dict(views))
    monkeypatch.setattr(tools, "remember_view", lambda c, key, kind, view_id, file_id, name="": views.update(
        {key: {"type": kind, "view_id": view_id, "file_id": file_id, "name": name}}))
    monkeypatch.setattr(tools, "forget_view", lambda c, key: views.pop(key, None))
    monkeypatch.setattr(tools, "watch_pr", lambda c, url, view_key="": False)
    monkeypatch.setattr(tools, "unwatch_view", lambda c, key: None)
    return calls, responses


def test_tools_only_work_in_a_code_channel(slack):
    calls, _ = slack
    assert tools.set_view("CNOT", "html", "page", content="<html></html>").startswith("Error")
    assert calls == []


def test_an_html_tab_is_an_upsert_by_view_key_with_its_allowed_origins(slack):
    calls, responses = slack
    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct1", "content_version": 1}

    result = tools.set_view("CCODE", "html", "reports/coverage.html", "Coverage", "<!doctype html>",
                            resource_domains="https://cdn.jsdelivr.net")

    assert "Ct1" in result
    assert calls == [("agents.conversations.setView", {
        "channel_id": "CCODE", "type": "html", "name": "Coverage", "view_key": "reports/coverage.html",
        "content": "<!doctype html>", "csp": {"resource_domains": ["https://cdn.jsdelivr.net"]}})]


def test_a_pull_request_tab_sends_the_view_key_slack_requires(slack):
    """Every view type but diff needs a view_key; without one setView just answers
    missing_required_arg, which is what a PR tab used to do."""
    calls, responses = slack
    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct2", "content_version": 1}

    tools.set_view("CCODE", "pull_request",
                   pr_url="https://github.com/itzmetanjim/coolton/pull/16", name="PR 16")

    assert calls == [("agents.conversations.setView", {
        "channel_id": "CCODE", "type": "pull_request", "name": "PR 16",
        "pr_url": "https://github.com/itzmetanjim/coolton/pull/16",
        "view_key": "itzmetanjim/coolton#16"})]


def test_a_pull_request_tab_makes_the_channel_follow_that_pr(slack, monkeypatch, tmp_path):
    """agent.pr_watch polls the PRs recorded here; only a tab Slack actually saved counts."""
    from agent import code_channel_store as store

    monkeypatch.setattr(store, "CODE_CHANNEL_STORE_FILE", str(tmp_path / "code_channels.json"))
    store.register_code_channel("CCODE", "x", "UOWNER", "C0", "1.1")
    monkeypatch.setattr(tools, "watch_pr", store.watch_pr)
    _, responses = slack
    responses["agents.conversations.setView"] = {"ok": False, "error": "view_creation_failed"}
    tools.set_view("CCODE", "pull_request", pr_url="https://github.com/o/r/pull/3")
    assert store.watched_prs() == []

    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct3"}
    result = tools.set_view("CCODE", "pull_request", pr_url="https://github.com/o/r/pull/3")

    assert [(c, owner, key) for c, owner, key, _ in store.watched_prs()] == [("CCODE", "UOWNER", "o/r#3")]
    assert "follows this PR" in result


def test_removing_or_repointing_a_pull_request_tab_stops_following_its_pr(slack, monkeypatch, tmp_path):
    """A tab that's gone, or now shows another PR, mustn't keep waking coolton about the old one."""
    from agent import code_channel_store as store

    monkeypatch.setattr(store, "CODE_CHANNEL_STORE_FILE", str(tmp_path / "code_channels.json"))
    store.register_code_channel("CCODE", "x", "UOWNER", "C0", "1.1")
    monkeypatch.setattr(tools, "watch_pr", store.watch_pr)
    monkeypatch.setattr(tools, "unwatch_view", store.unwatch_view)
    _, responses = slack
    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct3"}

    tools.set_view("CCODE", "pull_request", view_key="pr", pr_url="https://github.com/o/r/pull/3")
    tools.set_view("CCODE", "pull_request", view_key="pr", pr_url="https://github.com/o/r/pull/4")
    tools.set_view("CCODE", "pull_request", pr_url="https://github.com/o/r/pull/5")
    assert sorted(key for _, _, key, _ in store.watched_prs()) == ["o/r#4", "o/r#5"]

    client = Mock()
    client.conversations_info.return_value = {"channel": {"properties": {"tabs": [
        {"id": "Ct3", "label": "PR", "type": "agent_view", "data": {}}]}}}
    responses["agents.conversations.listViews"] = {"ok": True, "views": [{"view_id": "Ct3", "view_key": "pr"}]}
    assert tools.remove_view(client, "CCODE", view_key="pr") == "Tab deleted."

    assert [key for _, _, key, _ in store.watched_prs()] == ["o/r#5"]


def test_a_saved_tab_slack_warns_about_says_so(slack):
    """setView saves a PR tab whose GitHub isn't connected but warns; it can't load, so
    "Tab added" alone would be wrong."""
    _, responses = slack
    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct2", "warning": "github_not_connected",
                                                 "response_metadata": {"warnings": ["github_not_connected"]}}

    result = tools.set_view("CCODE", "pull_request", pr_url="https://github.com/o/r/pull/1")

    assert "Tab added" in result and result.count("github_not_connected") == 1 and "can't load" in result


def test_a_pull_request_tab_keeps_an_explicit_view_key_and_any_other_url(slack):
    calls, _ = slack

    tools.set_view("CCODE", "pull_request", "billing#42", pr_url="https://github.com/borant/billing/pull/42")
    assert calls[0][1]["view_key"] == "billing#42"

    calls[:] = []
    tools.set_view("CCODE", "pull_request", pr_url="https://gitlab.com/borant/billing/merge_requests/42")
    assert calls[0][1]["view_key"] == "https://gitlab.com/borant/billing/merge_requests/42"


def test_tabs_are_sent_to_slack_one_at_a_time_per_channel(slack, monkeypatch):
    """Slack fails tab creations that race in one channel (view_creation_failed), and
    coolton makes several tabs with parallel tool calls."""
    import threading
    import time

    active, overlaps = [], []

    def call(method, **params):
        active.append(1)
        overlaps.append(len(active))
        time.sleep(0.05)
        active.pop()
        return {"ok": True, "view_id": params["view_key"]}

    monkeypatch.setattr(tools, "call", call)
    threads = [threading.Thread(target=tools.set_view, args=("CCODE", "html", f"t{i}", "", "<html></html>"))
               for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert overlaps == [1, 1, 1]


def test_an_empty_block_kit_tab_is_refused(slack):
    """Seen live: Slack accepts `blocks: []`, and the tab only shows "We can't fully display
    this message"."""
    calls, _ = slack
    assert tools.set_view("CCODE", "block_kit", "gallery", blocks="[]").startswith("Error")
    assert calls == []


def test_a_tab_rule_slack_wont_explain_is_caught_before_calling_it(slack):
    """Seen live: a multi-select in an actions block made setView answer a bare
    invalid_blocks (blocks.validate passes it)."""
    calls, responses = slack
    multi = {"type": "multi_static_select", "action_id": "m", "placeholder": {"type": "plain_text", "text": "p"},
             "options": [{"text": {"type": "plain_text", "text": "a"}, "value": "a"}]}
    result = tools.set_view("CCODE", "block_kit", "gallery", blocks=json.dumps([{"type": "actions", "elements": [multi]}]))
    assert "/0/elements/0" in result and calls == []

    responses["agents.conversations.setView"] = {"ok": False, "error": "invalid_blocks"}
    responses["blocks.validate"] = {"ok": False, "errors": [{"pointer": "/0/text", "message": "too long"}]}
    assert "/0/text: too long" in tools.set_view("CCODE", "block_kit", "gallery", blocks='[{"type": "divider"}]')


def test_a_new_canvas_tab_is_created_then_later_updated_in_place(slack):
    """Slack keeps no view_key for canvas tabs (and listViews leaves them out), so
    coolton remembers which canvas a key is to update it rather than add a second tab."""
    calls, responses = slack
    responses["canvases.create"] = {"ok": True, "canvas_id": "F1"}
    responses["agents.conversations.setView"] = {"ok": True, "view_id": "Ct1"}

    tools.set_view("CCODE", "canvas", "plan", "Plan", markdown="# Plan")
    assert [m for m, _ in calls] == ["canvases.create", "agents.conversations.setView"]
    assert calls[-1][1]["canvas_id"] == "F1" and calls[-1][1]["access_level"] == "comment"

    calls.clear()
    tools.set_view("CCODE", "canvas", "plan", markdown="# Plan v2")
    assert calls[-1] == ("agents.conversations.setCanvasContent",
                         {"channel": "CCODE", "canvas_id": "F1", "content": "# Plan v2"})


def test_every_tab_is_listed_readable_and_deletable_including_block_kit_and_canvas(slack, monkeypatch):
    """listViews leaves out Block Kit and canvas tabs; the channel's properties.tabs has
    them all, each with the file holding its content. Deleting a canvas tab deletes its
    canvas, which takes the tab with it (Slack's removeView can't remove canvas tabs)."""
    calls, responses = slack
    responses["agents.conversations.listViews"] = {"ok": True, "views": [
        {"view_id": "Ct1", "view_key": "page", "label": "Page", "file_id": "F1"}]}
    client = Mock()
    client.conversations_info.return_value = {"channel": {"properties": {"tabs": [
        {"id": "Ct1", "label": "Page", "type": "agent_view", "data": {"file_id": "F1"}},
        {"id": "Ct2", "label": "Sampler", "type": "agent_view", "data": {"file_id": "F2"}},
        {"id": "Ct3", "label": "Plan", "type": "canvas", "data": {"file_id": "F3"}}]}}}
    monkeypatch.setattr(tools, "_download", lambda c, file_id: f"content of {file_id}")

    listing = tools.list_views(client, "CCODE")
    assert "Page (html): view_key=page, view_id=Ct1" in listing
    assert "Sampler (html or block_kit): view_key unknown (use the view_id), view_id=Ct2" in listing
    assert "Plan (canvas)" in listing and "view_id=Ct3" in listing
    assert tools.read_view(client, "CCODE", view_id="Ct2") == "content of F2"

    calls.clear()
    tools.remove_view(client, "CCODE", view_id="Ct2")
    assert tools.remove_view(client, "CCODE", view_id="Ct3").endswith("Its canvas was deleted with it.")
    assert [c for c in calls if c[0] != "agents.conversations.listViews"] == [
        ("agents.conversations.removeView", {"channel_id": "CCODE", "view_id": "Ct2"}),
        ("canvases.delete", {"canvas_id": "F3"})]


def test_reading_a_canvas_includes_its_comments(slack):
    _, responses = slack
    tools.remember_canvas_view("CCODE", "plan", "F1", "Ct1")
    responses["agents.conversations.getCanvas"] = {"ok": True, "title": "Plan", "content": "1. Inventory", "comments": [
        {"user_id": "U1", "quoted_text": "1. Inventory", "text": "billing last?", "replies": [{"user_id": "U2", "text": "+1"}]}]}

    text = tools.read_canvas("CCODE", "plan")

    assert "1. Inventory" in text and "<@U1>" in text and "billing last?" in text and "+1" in text


@pytest.mark.parametrize("items,ok", [
    ('[{"key": "repo", "label": "a/b", "icon": "folder", "url": "https://github.com/a/b"}]', True),
    ('[{"key": "repo"}]', False),
    ('[{"key": "repo", "label": "x", "icon": "rocket"}]', False),
    ("not json", False),
])
def test_context_bar_items_are_checked(slack, items, ok):
    assert (tools.set_context_bar("CCODE", items) == "Context bar updated.") is ok


def test_context_bar_action_items_are_kept(slack, monkeypatch):
    """A context bar item with item_type "action" is a button Slack delivers as a
    code_channel_action event (which listeners.code_channel_app hands to coolton); the
    tool must not strip it (it used to)."""
    calls, responses = slack
    assert tools.set_context_bar("CCODE", '[{"key": "x", "label": "y", "item_type": "banana"}]').startswith("Error")
    assert tools.set_context_bar("CCODE", '[{"key": "x", "label": "y", "url": "https://example.com", "item_type": "action"}]').startswith("Error")
    assert tools.set_context_bar("CCODE", '[{"key": "x", "label": "y", "icon": "hierarchy", "item_type": "action"}]') \
        == "Context bar updated."
    assert calls[-1][1]["code_channel"]["context_bar_items"][0]["item_type"] == "action"


def test_pr_status_is_validated_and_sets_the_channels_property(slack):
    calls, responses = slack
    assert tools.set_pr_status("CCODE", "Open").startswith("Error")
    assert tools.set_pr_status("CCODE", " open ").startswith("Error")

    assert tools.set_pr_status("CCODE", "draft") == "Pull request status updated."
    assert tools.set_pr_status("CCODE", "") == "Pull request status cleared."
    assert calls == [
        ("agents.conversations.setProperties", {"channel_id": "CCODE", "code_channel": {"pr_status": "draft"}}),
        ("agents.conversations.setProperties", {"channel_id": "CCODE", "code_channel": {"pr_status": ""}}),
    ]


def test_agent_resource_is_partial_and_needs_at_least_one_field(slack):
    calls, responses = slack
    assert tools.set_agent_resource("CCODE").startswith("Error")

    tools.set_agent_resource("CCODE", url="https://example.com/doc", title="Design doc")
    assert calls[-1] == ("agents.conversations.setProperties", {
        "channel_id": "CCODE", "agent_resource": {"url": "https://example.com/doc", "title": "Design doc"}})


def test_session_status_is_set_through_thread_status_with_a_pin(monkeypatch):
    """The code-channel session belongs to the code channels app, so the call goes through
    agent.thread_status (channel-level), which pins suspended/closed so the turn's end
    doesn't flip them back to active."""
    sent = []
    monkeypatch.setattr("agent.code_channel_api.call", lambda method, **p: sent.append((method, p)) or {"ok": True})
    monkeypatch.setattr(tools, "is_code_channel", lambda c: c == "CCODE")

    assert tools.set_session_status("CCODE", "watching").startswith("Error")
    assert tools.set_session_status("CCODE", "suspended") == "Session status set to suspended."
    assert sent == [("agents.sessions.setStatus", {"channel_id": "CCODE", "status": "suspended"})]


def test_slash_commands_lose_a_leading_slash_and_bad_names_are_refused(slack):
    calls, _ = slack
    tools.set_commands("CCODE", '[{"name": "/run-tests", "description": "Run the tests"}]')
    assert calls[-1][1]["commands"] == [{"name": "run-tests", "description": "Run the tests"}]
    assert tools.set_commands("CCODE", '[{"name": "Run Tests", "description": "x"}]').startswith("Error")


def test_archiving_posts_the_summary_and_archives_without_it_when_there_is_no_origin(slack, monkeypatch):
    calls, responses = slack
    unregistered = []
    monkeypatch.setattr("agent.code_channel_store.unregister_code_channel", unregistered.append)
    archive_results = iter([{"ok": False, "error": "no_origin_link"}, {"ok": True}])

    def call(method, **params):
        calls.append((method, params))
        return next(archive_results)

    monkeypatch.setattr(tools, "call", call)
    client = Mock()
    client.chat_postMessage.return_value = {"ts": "9.9"}

    tools.archive(client, "CCODE", "done: shipped the fix", "U0ASKER1")

    client.chat_postMessage.assert_called_once_with(
        channel="CCODE", markdown_text="done: shipped the fix\n\n_Archived by <@U0ASKER1>._")
    assert [p for _, p in calls] == [{"channel_id": "CCODE", "summary_message_ts": "9.9"}, {"channel_id": "CCODE"}]
    client.chat_delete.assert_not_called()
    assert unregistered == ["CCODE"]


def test_a_failed_archive_takes_back_its_message(slack, monkeypatch):
    calls, responses = slack
    responses["agents.conversations.archive"] = {"ok": False, "error": "restricted_action"}
    client = Mock()
    client.chat_postMessage.return_value = {"ts": "9.9"}

    result = tools.archive(client, "CCODE", "", "U0ASKER1")

    assert result.startswith("Error")
    client.chat_postMessage.assert_called_once_with(channel="CCODE", markdown_text="_Archived by <@U0ASKER1>._")
    client.chat_delete.assert_called_once_with(channel="CCODE", ts="9.9")


def test_a_banned_persons_command_gets_nothing_posted(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda user_id: user_id == "UBANNED")
    coolton, app_client = Mock(), Mock()

    code_channel_app.handle_command({"command": "/run-tests", "text": "<!channel>", "channel_id": "CCODE",
                                     "user_id": "UBANNED"}, app_client, coolton)

    coolton.chat_postMessage.assert_not_called()
    app_client.conversations_invite.assert_not_called()


def test_a_commands_text_never_pings_a_group(monkeypatch):
    monkeypatch.setattr("agent.ban_store.is_banned", lambda user_id: False)
    monkeypatch.setattr(code_channel_app, "handle_code_channel_app_mention", lambda *a: None)
    coolton = Mock()
    coolton.chat_postMessage.return_value = {"ts": "1.1"}

    code_channel_app.handle_command({"command": "/run-tests", "text": "x` <!channel> `", "channel_id": "CCODE",
                                     "user_id": "U1"}, Mock(), coolton)

    assert "<!channel>" not in coolton.chat_postMessage.call_args.kwargs["text"]


def test_a_code_channel_session_is_set_by_the_code_channels_app(monkeypatch):
    sent = []
    monkeypatch.setattr("agent.code_channel_api.call", lambda method, **p: sent.append((method, p)) or {"ok": True})
    client = Mock()

    thread_status._call(client, "agents.sessions.setStatus", "CCODE", "", status="processing")

    assert sent == [("agents.sessions.setStatus", {"channel_id": "CCODE", "status": "processing"})]
    client.api_call.assert_not_called()


def test_a_slash_command_or_button_reaches_coolton_as_that_persons_message(monkeypatch):
    handed = []
    monkeypatch.setattr(code_channel_app, "handle_code_channel_app_mention", lambda event, a, c: handed.append(event))
    coolton = Mock()
    coolton.chat_postMessage.return_value = {"ts": "5.5"}

    code_channel_app.handle_command({"command": "/run-tests", "text": "auth", "channel_id": "CCODE",
                                     "user_id": "U1"}, Mock(), coolton)
    code_channel_app.handle_block_action({"channel": {"id": "CCODE"}, "user": {"id": "U2"}, "actions": [
        {"type": "button", "action_id": "approve", "text": {"text": "Approve"}, "value": "yes"}]}, Mock(), coolton)

    assert coolton.chat_postMessage.call_args_list[0].kwargs["text"] == "<@U1> ran `/run-tests auth`"
    assert [(e["user"], e["text"], e["ts"]) for e in handed] == [
        ("U1", "/run-tests auth", "5.5"),
        ("U2", '[used button "Approve" (value: yes) [action_id: approve] in one of your Block Kit tabs]', "5.5")]


def test_tab_inputs_only_ride_along_with_a_button(monkeypatch):
    handed = []
    monkeypatch.setattr(code_channel_app, "handle_code_channel_app_mention", lambda event, a, c: handed.append(event))
    coolton = Mock()
    coolton.chat_postMessage.return_value = {"ts": "5.5"}
    state = {"values": {
        "b1": {"env": {"type": "static_select", "selected_option": {"text": {"text": "Production"}, "value": "prod"}}},
        "b2": {"checks": {"type": "checkboxes", "selected_options": []}},
        "b3": {"go": {"type": "button"}}}}
    select = {"type": "static_select", "action_id": "env", "selected_option": {"value": "prod"}}

    code_channel_app.handle_block_action({"channel": {"id": "CCODE"}, "user": {"id": "U2"}, "actions": [select],
                                          "state": state}, Mock(), coolton)
    assert handed == []

    code_channel_app.handle_block_action({"channel": {"id": "CCODE"}, "user": {"id": "U2"}, "actions": [
        {"type": "button", "action_id": "go", "text": {"text": "Deploy"}, "value": "now"}],
        "view": {"state": state}}, Mock(), coolton)
    assert handed[0]["text"].endswith(
        "in one of your Block Kit tabs]\nThe tab's inputs at the time:\n"
        "- env: Production (prod)\n- checks: nothing selected")
    assert "• env: Production (prod)" in coolton.chat_postMessage.call_args.kwargs["text"]


def test_the_stop_button_in_a_code_channel_stops_coolton_there(monkeypatch):
    stopped = []
    monkeypatch.setattr("agent.active_runs.is_run_active", lambda c, t: True)
    monkeypatch.setattr("agent.stop_store.request_stop", lambda c, t: stopped.append((c, t)))

    code_channel_app.handle_session_stopped({"channel": "CCODE"}, Mock())

    assert stopped == [("CCODE", "")]
