from datetime import datetime


def build_app_home_view(
    install_url: str | None = None,
    is_connected: bool = False,
    endpoints: list[dict] | None = None,
    text_endpoint_id: str | None = None,
    image_endpoint_id: str | None = None,
    has_instructions: bool = False,
    reminders: list[dict] | None = None,
    has_policy_consent: bool = False,
    mcp_servers: list[dict] | None = None,
    is_admin: bool = False,
    trace_style: str = "detailed",
    usage_text: str = "",
) -> dict:
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Policy consent*\n" + ("You are opted in to the Coolton policy." if has_policy_consent else "You have not opted in to the Coolton policy yet.")}},
        {"type": "actions", "elements": [{"type": "button", "action_id": "policy_opt_out", "text": {"type": "plain_text", "text": "opt out", "emoji": True}, "style": "danger", "confirm": {"title": {"type": "plain_text", "text": "opt out of Coolton?"}, "text": {"type": "mrkdwn", "text": "Coolton will ask for consent again before processing future requests."}, "confirm": {"type": "plain_text", "text": "opt out"}, "deny": {"type": "plain_text", "text": "cancel"}}}]},
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "coolton"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "Send me a *DM* or *mention me in a channel* to get started. I can search the web, analyze images, generate diagrams, run code in a sandbox, schedule reminders, and more.",
            },
        },
        {"type": "divider"},
    ]

    # BYOK section
    endpoints = endpoints or []
    ep_count = len(endpoints)

    if ep_count == 0:
        byok_status = "not configured"
    else:
        byok_status = f"{ep_count} endpoint{'s' if ep_count != 1 else ''} configured"

    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"*BYOK — Bring Your Own Key*\n{byok_status}. Use your own OpenAI-compatible endpoints instead of the global key."},
    })

    blocks.append({
        "type": "actions",
        "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Add Endpoint", "emoji": True}, "action_id": "byok_add"},
        ],
    })

    # List each endpoint
    for ep in endpoints:
        ep_id = ep["id"]
        name = ep["name"]
        model = ep["model"]
        base_url = ep["base_url"]
        is_text = ep_id == text_endpoint_id
        is_image = ep_id == image_endpoint_id
        tags = []
        if is_text:
            tags.append("text")
        if is_image:
            tags.append("image")
        tag_str = f" _[{', '.join(tags)}]_" if tags else ""

        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{name}* — `{model}`{tag_str}\n`{base_url}`"},
        })
        blocks.append({
            "type": "actions",
            "elements": [
                {"type": "button", "text": {"type": "plain_text", "text": "Edit"}, "action_id": f"byok_edit_{ep_id}"},
                {"type": "button", "text": {"type": "plain_text", "text": "Delete", "emoji": True}, "action_id": f"byok_delete_{ep_id}"},
            ],
        })

    if ep_count > 0:
        blocks.append({"type": "divider"})

    # Custom instructions
    if has_instructions:
        instructions_status = "Your custom instructions are active."
    else:
        instructions_status = "No custom instructions yet. Set some to shape how coolton talks to you."
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"*Custom Instructions*\n{instructions_status}"},
    })
    blocks.append({
        "type": "actions",
        "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Edit Instructions", "emoji": True}, "action_id": "instructions_open"},
        ],
    })

    if usage_text:  # today's use against the daily budgets (agent.usage_budget)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": usage_text}})

    # How a turn's progress is shown (agent.user_prefs)
    trace_options = [
        {"text": {"type": "plain_text", "text": "Detailed: every step with its output"}, "value": "detailed"},
        {"text": {"type": "plain_text", "text": "Compact: a few steps, one line per action"}, "value": "compact"},
    ]
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Thinking trace*\nHow coolton shows what it's doing during a turn."},
        "accessory": {
            "type": "static_select",
            "action_id": "trace_style_select",
            "options": trace_options,
            "initial_option": next((o for o in trace_options if o["value"] == trace_style), trace_options[0]),
        },
    })

    # TEXT default dropdown
    text_options = [{"text": {"type": "plain_text", "text": "Use global key (no BYOK)"}, "value": "none"}]
    text_initial = "none"
    for ep in endpoints:
        opt = {"text": {"type": "plain_text", "text": f"{ep['name']} — {ep['model']}"}, "value": ep["id"]}
        text_options.append(opt)
        if ep["id"] == text_endpoint_id:
            text_initial = ep["id"]

    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Default text model:*"},
        "accessory": {
            "type": "static_select",
            "action_id": "byok_select_text",
            "options": text_options,
            "initial_option": next((o for o in text_options if o["value"] == text_initial), text_options[0]),
        },
    })

    # IMAGE default dropdown
    image_options = [{"text": {"type": "plain_text", "text": "Disable image generation"}, "value": "none"}]
    image_initial = "none"
    for ep in endpoints:
        opt = {"text": {"type": "plain_text", "text": f"{ep['name']} — {ep['model']}"}, "value": ep["id"]}
        image_options.append(opt)
        if ep["id"] == image_endpoint_id:
            image_initial = ep["id"]

    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Default image model:*"},
        "accessory": {
            "type": "static_select",
            "action_id": "byok_select_image",
            "options": image_options,
            "initial_option": next((o for o in image_options if o["value"] == image_initial), image_options[0]),
        },
    })

    blocks.append({"type": "divider"})

    # REMINDERS section
    reminders = reminders or []
    pending_reminders = [r for r in reminders if not r.get("sent", False)]
    
    if not pending_reminders:
        reminders_text = "No pending reminders."
    else:
        reminders_text = f"*{len(pending_reminders)} pending reminder{'s' if len(pending_reminders) != 1 else ''}:*\n"
        for r in pending_reminders[:5]:
            due = datetime.fromtimestamp(r["due_at"]).strftime("%b %d %H:%M")
            text_preview = r["text"][:80] + ("..." if len(r["text"]) > 80 else "")
            reminders_text += f"• `#{r['id']}` — {text_preview} (due {due})\n"
        if len(pending_reminders) > 5:
            reminders_text += f"  _...and {len(pending_reminders) - 5} more_"

    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"*⏰ Reminders*\n{reminders_text}"},
    })

    # Fallback cache section
    blocks.append({"type": "divider"})
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*AI Fallback Cache*\nEvery 30 minutes coolton re-tests every provider in the background and updates which one to use first, so it never has to wait or retry to find a working one. Clearing wipes that and re-probes immediately."},
    })
    cache_buttons = [
        {"type": "button", "text": {"type": "plain_text", "text": "Clear Fallback Cache", "emoji": True}, "action_id": "fallback_cache_clear", "style": "danger"},
    ]
    # Provider tests spend real model calls — maintainer-only (see
    # listeners/actions/test_providers.py, which re-checks on click).
    if is_admin:
        cache_buttons += [
            {"type": "button", "text": {"type": "plain_text", "text": "Test All Providers", "emoji": True}, "action_id": "test_providers"},
            {"type": "button", "text": {"type": "plain_text", "text": "Test a Provider", "emoji": True}, "action_id": "test_provider_open"},
        ]
    blocks.append({"type": "actions", "elements": cache_buttons})

    # MCP section
    if is_connected:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "🟢 *Slack MCP Server is connected.*"},
        })
    elif install_url:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"🔴 *Slack MCP Server is disconnected.* <{install_url}|Connect the Slack MCP Server.>"},
        })
    else:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "🔴 *Slack MCP Server is disconnected.*"},
        })

    # Custom (user-registered) MCP servers
    blocks.append({"type": "divider"})
    mcp_servers = mcp_servers or []
    server_count = len(mcp_servers)
    servers_status = "not configured" if server_count == 0 else f"{server_count} server{'s' if server_count != 1 else ''} connected"
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"*Your MCP Servers*\n{servers_status}. Connect your own MCP servers (Notion, Linear, etc), over Streamable HTTP or SSE — coolton loads their tools on every message."},
    })
    blocks.append({
        "type": "actions",
        "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": "Add MCP Server", "emoji": True}, "action_id": "mcp_server_add"},
        ],
    })
    for server in mcp_servers:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{server['name']}*\n`{server['url']}` "
                     f"({'SSE' if server.get('transport') == 'sse' else 'Streamable HTTP'})"},
        })
        blocks.append({
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Remove", "emoji": True},
                    "action_id": f"mcp_server_delete_{server['id']}",
                    "style": "danger",
                },
            ],
        })

    # Footer: which commit is actually running
    from agent.version import COMMIT_SHORT_HASH, COMMIT_URL
    blocks.append({"type": "divider"})
    commit_text = f"<{COMMIT_URL}|`{COMMIT_SHORT_HASH}`>" if COMMIT_URL else f"`{COMMIT_SHORT_HASH}`"
    blocks.append({
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": f"Running commit {commit_text}"}],
    })

    return {"type": "home", "blocks": blocks}