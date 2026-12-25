from dataclasses import dataclass, field

from slack_sdk import WebClient

from agent.turn_guard import TurnGuard


@dataclass
class AgentDeps:
    client: WebClient
    user_id: str
    channel_id: str
    thread_ts: str
    message_ts: str
    # Platform adapter is optional for backwards-compatible Slack callers.
    platform: object | None = None
    # Current-conversation transport (agent.surface.Surface) — how tools talk about
    # THIS thread (post text/images/files, react, show progress), as opposed to
    # deps.client, which every genuinely-Slack tool (posting to another channel,
    # Slack search, the Slack MCP toolset) keeps using directly. None for every
    # caller that predates this (kevinton, subagents, the scheduler, summarize_thread's
    # direct call) — get_surface() lazily builds a SlackSurface from deps.client for
    # them, so they need zero changes.
    surface: object | None = None
    user_token: str | None = None
    # The real person an automated turn (background job / `wait` wake-up, whose
    # user_id is the synthetic "AUTOMATED") acts for — who tool-posted
    # messages are credited to (agent.attribution.attribution_user_id).
    on_behalf_of: str = ""
    # Set for a scheduled task's run (agent.scheduler): `quiet` shows no plan block or
    # status, and `scheduled_task_id` is the task complete_scheduled_task_tool may end.
    quiet: bool = False
    scheduled_task_id: str = ""
    # A weekly maintenance run (agent.maintenance), or the maintainer's turn in its thread:
    # the only runs that get the maintenance tools (feedback, conversation logs, probes).
    maintenance: bool = False
    # Set for kevinton's runs: skill changes it makes always go through
    # maintainer review, whoever's turn it was reading (agent.skill_review).
    skill_review_required: bool = False
    skill_review_source: str = ""  # who a reviewed skill change comes from: kevinton, the maintenance run
    custom_instructions: str = ""
    # The custom-instructions block run_agent put in this turn's prompt (agent.turn_guard.kept_from_others).
    custom_instructions_block: str = ""
    plan_ts: str | None = None
    plan_tasks: dict = field(default_factory=dict)
    # Earlier plan messages of this turn, full and frozen (agent.plan_block._roll_over_if_full).
    plan_earlier_ts: list = field(default_factory=list)
    # The plan block's stream, while it streams (agent.plan_block.PlanStream).
    plan_stream: object | None = None
    should_skip: bool = False
    halt_reason: str = ""
    model_used: str = ""
    run_started_at: float = 0.0
    # Set from a `[!WITH:tag]` directive in the user's message (see
    # agent/provider_config.extract_tag_directive) — forces the provider
    # fallback chain to only try models carrying this tag for the turn.
    provider_tag_filter: str | None = None
    # Set by agent.usage_budget.check_turn for a person over today's budget who has their
    # own model: the run may use only that (BYOK), never fall through to coolton's providers.
    byok_only: bool = False
    # Set from a `[!FAST]` directive (agent.fast_mode): this turn values speed over
    # thoroughness (default reasoning effort, no research rules).
    fast: bool = False
    # Set from a `[!DEBUG]` directive (agent.debug_timing): records where the
    # turn's time goes and posts a breakdown in the thread after the reply.
    debug_timer: object | None = None
    # Declared context_window of the model the provider chain is using this
    # turn (0 if unknown, e.g. BYOK) — history compaction sizes itself by it.
    model_context_window: int = 0
    # That model's own `compact_at` from providers.json (0 if none): compact history
    # past this many tokens instead of the usual share of the window.
    model_compact_at: int = 0
    # Tokens that model's requests carry beyond their messages (tool definitions etc.),
    # as last measured (agent.observational_memory.request_overhead).
    model_request_overhead: int = 0
    # Slack tool calls made this turn (agent.slack_budget caps them).
    slack_calls: int = 0
    # What this turn reacted to its message with; set once, so it never reacts twice
    # (agent.tools.emoji_reaction).
    reacted_with: str = ""
    # agent.tool_preload: the in-flight Jev request (started at turn start),
    # and the deferred tool groups it decided to load for this turn.
    tool_preload: object | None = None
    preloaded_tool_groups: set = field(default_factory=set)
    # This turn's message as the user sent it (for abuse reports; agent.abuse_report).
    request_text: str = ""
    # Abuse categories Jev flagged on this message, ones reported this turn, and the
    # category that stopped the request (agent.abuse_report).
    abuse_flags: set = field(default_factory=set)
    abuse_reported: set = field(default_factory=set)
    abuse_stop: str = ""
    # Toolsets reached through search_tools/call_tool (agent.deferred_tools), set by run_agent.
    hidden_toolsets: list = field(default_factory=list)
    # Names of the tools in the model's own list this turn, so search_tools can say so.
    visible_tool_names: set = field(default_factory=set)
    # A subagent's copy of the turn's deps points at the turn's own deps here, where the
    # per-turn limits (agent.slack_budget) are counted (agent.subagents.subagent_deps).
    parent_deps: object | None = None
    # Tools this run may not call, including through code_mode (a subagent's exclusions).
    excluded_tools: frozenset = frozenset()
    # Snapshot of the in-progress message history, captured right before a
    # `!stop` halts the run (see plan_block.before_tool). Lets run_agent keep
    # everything up to the halt (the user's message, any completed tool
    # round-trips) instead of reverting the thread to its pre-turn state.
    halted_messages: list | None = None
    # Set by skip(preserve=True) — the turn did real work before deciding not
    # to send a final reply (started a background job, sent a status update)
    # and that must stay in history and keep its plan/thinking block, instead
    # of being discarded as if the turn never happened (skip()'s default).
    skip_preserve: bool = False
    # How long (seconds) the sandbox stays up after the last action before
    # agent.sandbox_keepalive auto-pauses it, while a VNC stream is being watched —
    # 0 (the default, reset at the start of every turn) means "pause immediately after
    # each command", the normal/cheap behavior. computer_stream_tool and
    # agent_browser_stream_tool set this to 120 when they start a stream; the model can
    # override it via set_sandbox_keepalive_tool.
    sandbox_keepalive_seconds: float = 0.0
    # Last time (time.time()) a desktop screenshot was posted to the thread as its
    # own message (agent.agent._maybe_post_screenshot). Throttles computer_use's
    # "screenshot" action so a fast click/screenshot loop doesn't spam the channel.
    last_screenshot_post_ts: float = 0.0
    # Progressive checkpoint of "everything safe to resume from" for the CURRENT
    # provider-chain attempt (agent.agent._run_with_provider_chain) — reassigned (a new
    # list, never mutated in place) on every tool call by agent.plan_block's
    # before_tool_execute hook via _messages_safe_for_resume. If one provider fails
    # mid-turn AFTER real tool calls already ran (Slack messages posted, sandbox
    # commands run, etc.), the next fallback attempt resumes from here instead of
    # silently restarting from the turn's original pre-tool-call history — which
    # otherwise looks to the user like the agent "randomly reset" mid-turn, since the
    # new model has no memory of what the previous one already did. None (the default,
    # reset at the start of every run_agent() call) means no progress has been
    # checkpointed yet. Subagents and kevinton never wire up build_plan_hooks(), so this
    # field is naturally inert (never reassigned) for their own _run_with_provider_chain
    # calls even though they share this same AgentDeps type.
    last_attempt_messages: list | None = None
    # This run's tool calls and loop-check verdicts so far (agent.loop_check).
    loop_watch: object | None = None
    # Personal MCP tools vs. other people's messages, per turn (agent.turn_guard). A
    # subagent's shallow copy shares it with its turn.
    turn_guard: TurnGuard = field(default_factory=TurnGuard)
    # A subagent's final reply was already sent back once for missing the report format
    # (agent.subagent_report.check_report), so the next one is accepted as it is.
    report_retry_used: bool = False
    # How this turn's progress is shown in Slack: "detailed" or "compact" (agent.user_prefs);
    # the compact trace's steps so far (agent.compact_trace).
    trace_style: str = "detailed"
    compact_trace: object | None = None

    def get_surface(self):
        """The current-conversation Surface for this turn — see agent.surface.get_surface."""
        from agent.surface import get_surface as _get_surface
        return _get_surface(self)
