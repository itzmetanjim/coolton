import logging
import os
import threading

from dotenv import load_dotenv

# Must run before any `agent`-package import: agent.platforms.slack builds its
# SYSTEM_PROMPT as a module-level f-string that reads COOLTON_BOT_ID/
# COOLTON_USER_ID from os.environ ONCE at import time (see build_context_prompt
# for the per-turn equivalent, which re-reads correctly every time). Loading
# .env after that import would permanently bake in empty ids for the process's
# whole lifetime — the model would then see two contradictory values for its
# own identity in the same prompt, every turn.
load_dotenv(dotenv_path=".env", override=False)

from slack_bolt import App  # noqa: E402
from slack_bolt.adapter.socket_mode import SocketModeHandler  # noqa: E402
from slack_sdk import WebClient  # noqa: E402

from agent import get_model  # noqa: E402
from agent.admin_alerts import notify_admin  # noqa: E402
from listeners import register_listeners  # noqa: E402
from agent.scheduler import start_scheduler  # noqa: E402
from agent.redact import set_notifier  # noqa: E402
from agent.token_rotation import start_token_rotation  # noqa: E402

# slack_bolt auto-enables OAuth multi-team mode when these are in the
# environment; they are used only by the separate oauth-server service.
os.environ.pop("SLACK_CLIENT_ID", None)
os.environ.pop("SLACK_CLIENT_SECRET", None)
get_model()  # Fail fast if no AI provider key is configured

# DEBUG floods logs with slack_bolt/urllib3/requests/apscheduler internals AND
# bypasses redact.py's secret scrubbing (that only wraps agent tool I/O, not raw
# library debug output) — default to INFO, opt into DEBUG explicitly.
logging.basicConfig(level=os.environ.get("COOLTON_LOG_LEVEL", "INFO").upper())

app = App(
    token=os.environ.get("SLACK_BOT_TOKEN"),
    client=WebClient(
        base_url=os.environ.get("SLACK_API_URL", "https://slack.com/api"),
        token=os.environ.get("SLACK_BOT_TOKEN"),
    ),
)

def _notify_token_leak(keys, context):
    notify_admin(
        f"⚠️ A secret token appeared in coolton output and was redacted.\n"
        f"Keys: {', '.join(keys)}\nContext: {context or 'unknown'}",
        dedupe_key="token-leak", min_interval_seconds=60,
    )


set_notifier(_notify_token_leak)
from agent.credentials_request import restore_redaction  # noqa: E402

restore_redaction()  # credentials people gave coolton stay redacted after a restart

start_token_rotation()
register_listeners(app)
from listeners.code_channel_app import start_code_channel_app  # noqa: E402

start_code_channel_app(app.client)
start_scheduler(app)


def _start_web_ui() -> None:
    """coolton's web UI (coolton.tanjim.org), on a daemon thread in this same
    process — NOT a second process. It shares agent.active_runs,
    agent.steering_store, and thread_context.conversation_store in memory with
    the Slack side (see web/runner.py), and thread_context's own store persists
    by writing a snapshot of the ENTIRE conversation store to disk, which a
    second process would race and clobber.
    """
    from web.server import run as run_web_server

    threading.Thread(target=run_web_server, daemon=True, name="coolton-web-ui").start()


def _resume_orphaned_runs() -> None:
    """Pick back up any Slack or web turn that was still running the last
    time this process died (crash, or `systemctl restart` mid-response) —
    see agent.inflight_runs / listeners.events.turn.resume_orphaned_runs.

    Must run BEFORE _start_web_ui(): its own startup repair
    (web.conversation_log.repair_orphaned_turns, run from the web server's
    lifespan) needs to already know which conversations are being resumed
    here, or it would race this function and mark one of them errored out
    right as it's being resumed instead.
    """
    from listeners.events.turn import resume_orphaned_runs
    from web import conversation_log as log

    resumed_web_ids = resume_orphaned_runs(app.client, logging.getLogger(__name__))
    log.set_resuming_conversation_ids(resumed_web_ids)


from agent import langfuse_tracing  # noqa: E402

langfuse_tracing.setup()  # before any agent runs, resumed ones included
_resume_orphaned_runs()
_start_web_ui()

from agent.feature_guide_canvas import start_background_sync  # noqa: E402

start_background_sync(app.client)  # the public feature guide canvas, only when the guide changed

if __name__ == "__main__":
    from agent import huddle, shutdown  # noqa: F401  (huddle registers its own shutdown cleanup)

    shutdown.install()
    SocketModeHandler(app, os.environ.get("SLACK_APP_TOKEN")).start()
