from datetime import datetime, timezone

# Slack rejects the whole view (invalid_blocks, so nothing renders, not even Delete) when an
# option's text is over 75 chars, a select has over 100 options or a view over 100 blocks.
_MAX_OPTION_TEXT = 75
_MAX_OPTIONS = 100
_MAX_LISTED_ENDPOINTS = 10


def _clip(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _endpoint_option(ep: dict) -> dict:
    return {"text": {"type": "plain_text", "text": _clip(f"{ep['name']} — {ep['model']}", _MAX_OPTION_TEXT)},
            "value": ep["id"]}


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
    tips: bool = True,
    guide_url: str = "",
    usage_text: str = "",
    scheduled_tasks: list[dict] | None = None,
    triggers: list[dict] | None = None,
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
                "text": "Send me a *DM* or *mention me in a channel* to get started. I can search the web, analyze images, generate diagrams, run code in a sandbox, schedule reminders, and more."
                + (f"\n<{guide_url}|Everything coolton can do>, with examples." if guide_url else ""),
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

    # List each endpoint (the defaults first, so their Edit/Delete stay reachable)
    listed = sorted(endpoints, key=lambda ep: ep["id"] not in (text_endpoint_id, image_endpoint_id))
    for ep in listed[:_MAX_LISTED_ENDPOINTS]:
        ep_id = ep["id"]
        name = _clip(ep["name"], 100)
        model = _clip(ep["model"], 200)
        base_url = _clip(ep["base_url"], 300)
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

    if ep_count > _MAX_LISTED_ENDPOINTS:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
                       f"Showing {_MAX_LISTED_ENDPOINTS} of {ep_count}. Delete some to see the rest."}]})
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

    # The usage tip under each reply (agent.usage_tips)
    tip_options = [
        {"text": {"type": "plain_text", "text": "On: a short tip under replies"}, "value": "on"},
        {"text": {"type": "plain_text", "text": "Off"}, "value": "off"},
    ]
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Usage tips*\nA short tip under coolton's replies about a feature you might not know."},
        "accessory": {
            "type": "static_select",
            "action_id": "tips_select",
            "options": tip_options,
            "initial_option": tip_options[0 if tips else 1],
        },
    })

    # TEXT default dropdown
    text_options = [{"text": {"type": "plain_text", "text": "Use global key (no BYOK)"}, "value": "none"}]
    text_initial = "none"
    for ep in endpoints[: _MAX_OPTIONS - 1]:
        text_options.append(_endpoint_option(ep))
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
    for ep in endpoints[: _MAX_OPTIONS - 1]:
        image_options.append(_endpoint_option(ep))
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

    # REMINDERS and SCHEDULED TASKS, each with its own buttons (listeners.actions.schedule_actions)
    pending_reminders = [r for r in (reminders or []) if not r.get("sent", False) and not r.get("failed")]
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*⏰ Reminders*" + (
        "" if pending_reminders else "\nNo pending reminders. Ask coolton to set one.")}})
    for r in pending_reminders[:10]:
        due = f"<!date^{int(r['due_at'])}^{{date_short_pretty}} {{time}}|{datetime.fromtimestamp(r['due_at'], timezone.utc).strftime('%b %d %H:%M')} UTC>"
        preview = r["text"][:150] + ("..." if len(r["text"]) > 150 else "")
        blocks.append({
            "type": "section", "text": {"type": "mrkdwn", "text": f"{preview}\n_due {due}_"},
            "accessory": {"type": "button", "action_id": "reminder_cancel", "value": r["id"],
                          "text": {"type": "plain_text", "text": "Cancel"}},
        })
    if len(pending_reminders) > 10:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                       "text": f"...and {len(pending_reminders) - 10} more. Ask coolton to list them."}]})
    tasks = scheduled_tasks or []
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*🔁 Scheduled tasks*" + (
        "" if tasks or triggers else "\nNo scheduled tasks. Ask coolton to do something on a schedule.")}})
    for t in (triggers or [])[:10]:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"⚡ {t['prompt'][:150]}\n" + (
                f"_on {t['description']} in <#{t['channel_id']}>_" if t.get("watch")
                else f"_when <{t['link']}|this message> reaches {t['description']}_")},
            "accessory": {"type": "button", "action_id": "trigger_cancel", "value": t["id"],
                          "text": {"type": "plain_text", "text": "Cancel"}},
        })
    if len(tasks) > 10:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                       "text": f"Showing 10 of {len(tasks)}. Ask coolton to list the rest."}]})
    for t in tasks[:10]:
        preview = t["prompt"][:150] + ("..." if len(t["prompt"]) > 150 else "")
        state = "paused" if t["paused"] else (
            f"next <!date^{int(t['next_run_at'])}^{{date_short_pretty}} {{time}}|soon>" if t.get("next_run_at") else "active")
        state += " · quiet" if t.get("quiet") else ""
        state += f" · until: {t['until'][:100]}" if t.get("until") else ""
        where = "the web UI" if t["channel_id"] == "web" else f"<#{t['channel_id']}>"
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": f"{preview}\n_`{t['cron']}` ({t['timezone']}) in {where} · {state}_"
                               + _task_run_line(t)}})
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "action_id": "sched_task_run_now", "value": t["id"],
             "text": {"type": "plain_text", "text": "Run now"}},
            {"type": "button", "action_id": "sched_task_resume" if t["paused"] else "sched_task_pause", "value": t["id"],
             "text": {"type": "plain_text", "text": "Resume" if t["paused"] else "Pause"}},
            {"type": "button", "action_id": "sched_task_delete", "value": t["id"], "style": "danger",
             "text": {"type": "plain_text", "text": "Delete"},
             "confirm": {"title": {"type": "plain_text", "text": "Delete this task?"},
                         "text": {"type": "mrkdwn", "text": "It stops running. This can't be undone."},
                         "confirm": {"type": "plain_text", "text": "Delete"}, "deny": {"type": "plain_text", "text": "Cancel"}}},
        ]})

    # Fallback cache section. Clearing it and provider tests spend real model calls —
    # maintainer-only (listeners/actions/fallback_cache_actions.py and test_providers.py
    # re-check on click).
    if is_admin:
        blocks.append({"type": "divider"})
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": "*AI Fallback Cache*\nEvery 30 minutes coolton re-tests every provider in the background and updates which one to use first, so it never has to wait or retry to find a working one. Clearing wipes that and re-probes immediately."},
        })
        cache_buttons = [
            {"type": "button", "text": {"type": "plain_text", "text": "Clear Fallback Cache", "emoji": True}, "action_id": "fallback_cache_clear", "style": "danger"},
            {"type": "button", "text": {"type": "plain_text", "text": "Test All Providers", "emoji": True}, "action_id": "test_providers"},
            {"type": "button", "text": {"type": "plain_text", "text": "Test a Provider", "emoji": True}, "action_id": "test_provider_open"},
            # agent.feature_guide_canvas: re-renders and re-uploads the feature guide canvas.
            {"type": "button", "text": {"type": "plain_text", "text": "Resync feature guide", "emoji": True}, "action_id": "feature_guide_resync"},
            # agent.maintenance: the weekly maintenance run, now (still only while HCAI is up).
            {"type": "button", "text": {"type": "plain_text", "text": "Run maintenance now", "emoji": True}, "action_id": "maintenance_run_now"},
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


def _task_run_line(t: dict) -> str:
    """A scheduled task's last run (linked to its thread) and its failure streak, if any."""
    line = ""
    if t.get("last_run_at"):
        when = f"<!date^{int(t['last_run_at'])}^{{date_short_pretty}} {{time}}|recently>"
        line = f"\nlast run {when}" + (f" · <{t['last_run_link']}|see it>" if t.get("last_run_link") else "")
    failures = t.get("consecutive_failures") or 0
    if failures:
        error = (t.get("last_error") or "unknown error").replace("\n", " ")
        line += f"\n:warning: {failures} failed in a row: {error}"
    return line
