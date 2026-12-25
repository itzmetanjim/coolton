import re
from slack_bolt import App

from .feedback_buttons import handle_feedback_button
from .byok_actions import (
    handle_byok_add,
    handle_byok_select_text,
    handle_byok_select_image,
    byok_edit_pattern,
    byok_delete_pattern,
)
from .instructions_actions import (
    handle_instructions_open,
    handle_instructions_clear,
)
from .fallback_cache_actions import handle_fallback_cache_clear
from .test_providers import handle_test_provider_open, handle_test_providers
from .policy_actions import handle_policy_opt_in, handle_policy_opt_out
from .mcp_server_actions import handle_mcp_server_add, mcp_server_delete_pattern
from .handoff_actions import handle_handoff_cancel, handle_handoff_edit, handle_handoff_start
from .huddle_actions import handle_huddle_join_approve, handle_huddle_join_decline
from .human_control_actions import handle_human_control_done
from .credentials_actions import handle_credentials_decline, handle_credentials_open, handle_credentials_submit
from .card_prompt_actions import handle_card_prompt
from .edit_actions import handle_edit_reanswer
from .skill_review_actions import handle_skill_review_approve, handle_skill_review_reject
from .prefs_actions import handle_feature_guide_resync, handle_maintenance_run_now, handle_tips_select, handle_trace_style_select
from .poll_actions import handle_poll_close, handle_poll_vote
from .schedule_actions import (
    handle_reminder_cancel, handle_sched_task_delete, handle_sched_task_pause, handle_sched_task_resume,
    handle_sched_task_run_now, handle_trigger_cancel,
)


def register(app: App):
    app.action("feedback")(handle_feedback_button)
    app.action("byok_add")(handle_byok_add)
    app.action("byok_select_text")(handle_byok_select_text)
    app.action("byok_select_image")(handle_byok_select_image)
    app.action(re.compile(r"^byok_edit_(.+)$"))(byok_edit_pattern)
    app.action(re.compile(r"^byok_delete_(.+)$"))(byok_delete_pattern)
    app.action("instructions_open")(handle_instructions_open)
    app.action("instructions_clear")(handle_instructions_clear)
    app.action("trace_style_select")(handle_trace_style_select)
    app.action("tips_select")(handle_tips_select)
    app.action("feature_guide_resync")(handle_feature_guide_resync)
    app.action("maintenance_run_now")(handle_maintenance_run_now)
    app.action("reminder_cancel")(handle_reminder_cancel)
    app.action("sched_task_pause")(handle_sched_task_pause)
    app.action("sched_task_resume")(handle_sched_task_resume)
    app.action("sched_task_delete")(handle_sched_task_delete)
    app.action("sched_task_run_now")(handle_sched_task_run_now)
    app.action("trigger_cancel")(handle_trigger_cancel)
    app.action(re.compile(r"^poll_vote_\d+$"))(handle_poll_vote)
    app.action("poll_close")(handle_poll_close)
    app.action("fallback_cache_clear")(handle_fallback_cache_clear)
    app.action("test_providers")(handle_test_providers)
    app.action("test_provider_open")(handle_test_provider_open)
    app.action("policy_opt_in_join")(handle_policy_opt_in)
    app.action("policy_opt_in_no_join")(handle_policy_opt_in)
    app.action("policy_opt_out")(handle_policy_opt_out)
    app.action("mcp_server_add")(handle_mcp_server_add)
    app.action(re.compile(r"^mcp_server_delete_(.+)$"))(mcp_server_delete_pattern)
    app.action("skill_review_approve")(handle_skill_review_approve)
    app.action("skill_review_reject")(handle_skill_review_reject)
    app.action("huddle_join_approve")(handle_huddle_join_approve)
    app.action("huddle_join_decline")(handle_huddle_join_decline)
    app.action("handoff_start")(handle_handoff_start)
    app.action("handoff_edit")(handle_handoff_edit)
    app.action("handoff_cancel")(handle_handoff_cancel)
    app.action("human_control_done")(handle_human_control_done)
    app.action("credentials_open")(handle_credentials_open)
    app.action("credentials_decline")(handle_credentials_decline)
    app.view("credentials_submit")(handle_credentials_submit)
    app.action(re.compile(r"^card_prompt_\d+$"))(handle_card_prompt)
    app.action("edit_reanswer")(handle_edit_reanswer)
    # Last, so it only gets what nothing above handles: clicks on Block Kit coolton posted
    # in a message (link buttons included), which Slack still sends and expects acknowledged.
    app.action(re.compile(r".*"))(acknowledge_unhandled_action)


def acknowledge_unhandled_action(ack):
    ack()
