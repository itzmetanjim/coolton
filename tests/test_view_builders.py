from listeners.views.app_home_builder import build_app_home_view
from listeners.views.feedback_builder import build_feedback_blocks


def test_build_feedback_blocks():
    blocks = build_feedback_blocks()

    assert len(blocks) > 0
    # The block should contain a feedback action
    block_dict = blocks[0].to_dict()
    action_ids = [e["action_id"] for e in block_dict["elements"]]
    assert "feedback" in action_ids


def _section_texts(view):
    return [b["text"]["text"] for b in view["blocks"] if b["type"] == "section"]


def _button_ids(view):
    return [
        el["action_id"]
        for b in view["blocks"]
        if b["type"] == "actions"
        for el in b["elements"]
    ]


def test_build_app_home_view_default():
    """Default args (Socket Mode) — shows disconnected status with learn-more link."""
    view = build_app_home_view()

    assert view["type"] == "home"

    # Should have a header and a section
    block_types = [b["type"] for b in view["blocks"]]
    assert "header" in block_types
    assert "section" in block_types

    # Shows MCP status as disconnected
    mcp_section = next(t for t in _section_texts(view) if "Slack MCP Server" in t)
    assert "disconnected" in mcp_section


def test_build_app_home_view_connect():
    """install_url provided — shows disconnected status with install link."""
    view = build_app_home_view(install_url="https://example.com/slack/install")

    mcp_section = next(t for t in _section_texts(view) if "Slack MCP Server" in t)
    assert "disconnected" in mcp_section
    assert "https://example.com/slack/install" in mcp_section


def test_build_app_home_view_connected():
    """is_connected=True — shows connected status."""
    view = build_app_home_view(is_connected=True)

    mcp_section = next(t for t in _section_texts(view) if "Slack MCP Server" in t)
    assert "connected" in mcp_section


def test_byok_status_not_configured():
    view = build_app_home_view()
    text = " ".join(_section_texts(view))
    assert "not configured" in text


def test_byok_lists_endpoints():
    endpoints = [
        {"id": "ep_1", "name": "Mine", "model": "gpt-4o", "base_url": "https://api.openai.com/v1"},
        {"id": "ep_2", "name": "Ollama", "model": "llama3", "base_url": "http://localhost:11434/v1"},
    ]
    view = build_app_home_view(endpoints=endpoints, text_endpoint_id="ep_1")
    text = " ".join(_section_texts(view))
    assert "2 endpoints configured" in text
    assert "Mine" in text
    assert "gpt-4o" in text
    # text default tag shown only on the selected endpoint
    assert "_[text]_" in text
    assert "_[text, image]_" not in text


def test_byok_default_select_initial_option():
    endpoints = [{"id": "ep_1", "name": "Mine", "model": "gpt-4o", "base_url": "https://x"}]
    view = build_app_home_view(endpoints=endpoints, text_endpoint_id="ep_1", image_endpoint_id="ep_1")

    selects = [
        b["accessory"]
        for b in view["blocks"]
        if b["type"] == "section" and b.get("accessory", {}).get("type") == "static_select"
    ]
    text_select = next(s for s in selects if s["action_id"] == "byok_select_text")
    assert text_select["initial_option"]["value"] == "ep_1"

    image_select = next(s for s in selects if s["action_id"] == "byok_select_image")
    assert image_select["initial_option"]["value"] == "ep_1"


def test_custom_instructions_section_and_button():
    view = build_app_home_view()
    text = " ".join(_section_texts(view))
    assert "No custom instructions yet" in text
    assert "instructions_open" in _button_ids(view)


def test_custom_instructions_active():
    view = build_app_home_view(has_instructions=True)
    text = " ".join(_section_texts(view))
    assert "custom instructions are active" in text


def test_reminders_section_no_pending():
    view = build_app_home_view()
    text = " ".join(_section_texts(view))
    assert "No pending reminders" in text


def _button_values(view, action_id):
    return [b["accessory"]["value"] for b in view["blocks"]
            if b.get("accessory", {}).get("action_id") == action_id]


def test_reminders_section_lists_pending():
    reminders = [
        {"id": "r1", "text": "buy milk and eggs and bread", "due_at": 1700000000, "sent": False},
        {"id": "r2", "text": "already sent", "due_at": 1700000000, "sent": True},
    ]
    view = build_app_home_view(reminders=reminders)
    text = " ".join(_section_texts(view))
    assert "buy milk and eggs and bread" in text
    assert "already sent" not in text
    assert "r1" in _button_values(view, "reminder_cancel") and "r2" not in _button_values(view, "reminder_cancel")


def test_reminders_section_limits_preview():
    reminders = [
        {"id": f"r{i}", "text": f"task {i}", "due_at": 1700000000, "sent": False}
        for i in range(13)
    ]
    view = build_app_home_view(reminders=reminders)
    assert len(_button_values(view, "reminder_cancel")) == 10
    context = " ".join(e.get("text", "") for b in view["blocks"] if b["type"] == "context" for e in b["elements"])
    assert "...and 3 more" in context


def test_fallback_cache_clear_is_shown_only_to_the_maintainer():
    assert "fallback_cache_clear" not in _button_ids(build_app_home_view())
    assert "fallback_cache_clear" in _button_ids(build_app_home_view(is_admin=True))


def test_provider_test_buttons_are_shown_only_to_the_maintainer():
    assert "test_providers" not in _button_ids(build_app_home_view())
    assert "test_provider_open" not in _button_ids(build_app_home_view())
    admin_buttons = _button_ids(build_app_home_view(is_admin=True))
    assert "test_providers" in admin_buttons
    assert "test_provider_open" in admin_buttons


def test_mcp_servers_section_empty():
    view = build_app_home_view()
    buttons = _button_ids(view)
    assert "mcp_server_add" in buttons
    texts = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section"]
    assert any("not configured" in t and "MCP Servers" in t for t in texts)


def test_mcp_servers_section_lists_servers_with_delete_buttons():
    servers = [{"id": "mcp_abc", "name": "My Notion", "url": "https://mcp.example.com/mcp"}]
    view = build_app_home_view(mcp_servers=servers)
    buttons = _button_ids(view)
    assert "mcp_server_delete_mcp_abc" in buttons
    texts = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section"]
    assert any("My Notion" in t and "https://mcp.example.com/mcp" in t for t in texts)


def test_commit_hash_footer_present():
    view = build_app_home_view()
    context_blocks = [b for b in view["blocks"] if b["type"] == "context"]
    assert len(context_blocks) == 1
    footer_text = context_blocks[0]["elements"][0]["text"]
    assert "Running commit" in footer_text


def test_app_home_byok_options_fit_slacks_75_char_limit():
    """An over-long option makes views.publish fail, so the Home (and its Delete
    button for that endpoint) never renders."""
    ep = {"id": "e1", "name": "My very descriptive OpenRouter endpoint",
          "model": "anthropic/claude-opus-5.5-thinking-extended", "base_url": "https://openrouter.ai/api/v1"}
    view = build_app_home_view(endpoints=[ep], text_endpoint_id="e1", image_endpoint_id="e1")
    selects = {b["accessory"]["action_id"]: b["accessory"] for b in view["blocks"]
               if (b.get("accessory") or {}).get("action_id", "").startswith("byok_select_")}
    assert set(selects) == {"byok_select_text", "byok_select_image"}
    for select in selects.values():
        texts = [o["text"]["text"] for o in select["options"]] + [select["initial_option"]["text"]["text"]]
        assert all(len(t) <= 75 for t in texts), texts
        assert select["initial_option"]["value"] == "e1"


def test_app_home_with_many_endpoints_stays_under_100_blocks_and_keeps_defaults_listed():
    eps = [{"id": f"e{i}", "name": f"ep{i}", "model": "m", "base_url": "https://x.invalid/v1"} for i in range(40)]
    view = build_app_home_view(endpoints=eps, text_endpoint_id="e39")
    assert len(view["blocks"]) <= 100
    delete_ids = [el["action_id"] for b in view["blocks"] if b["type"] == "actions"
                  for el in b["elements"] if el["action_id"].startswith("byok_delete_")]
    assert "byok_delete_e39" in delete_ids
    assert any("Showing 10 of 40" in el.get("text", "") for b in view["blocks"] if b["type"] == "context"
               for el in b["elements"])
