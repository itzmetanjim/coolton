"""Everything coolton can do, written once: the source of truth for the feature guide.

Each Feature is one thing a person can use. It feeds three places, so they never drift:

- the public feature guide canvas (agent.feature_guide_canvas renders `render_canvas()`
  and keeps a Slack canvas in sync with it, one `##` section per feature);
- the usage tips under coolton's replies (agent.usage_tips: one random `tip`, with a
  "learn more" link to the feature's canvas section);
- the about-coolton skill (skills/about-coolton/SKILL.md: the block between the
  feature-guide markers is `render_skill_block()`, regenerated with
  `python -m agent.feature_guide --write-skill`).

tests/test_feature_guide.py fails when a user-facing tool, chat command, message tag or
message shortcut has no entry here (or isn't in INTERNAL_TOOLS), and when the skill's
block is out of date. Adding or changing a feature means updating its entry in the same
change, then regenerating the skill block.

Writing: plain and friendly, for teenagers in the Hack Club Slack. `summary` says what it
is in one or two sentences, `body` says why and how (with examples), `tip` is one short
line that says what the feature is for, so people know why they'd try it. No em dashes.
Titles are plain text (no Markdown) and unique, and no title may appear inside another:
the canvas sync finds each section by its header text.
"""
from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

CANVAS_TITLE = "coolton: everything it can do"


@dataclass(frozen=True)
class Feature:
    id: str  # stable: it keys the canvas section ids and the last tip someone saw
    title: str
    category: str
    summary: str
    body: str
    tip: str = ""  # "" never shows as a tip
    admin_only: bool = False  # documented, never advertised in tips
    tools: tuple[str, ...] = ()  # agent tools this entry covers
    commands: tuple[str, ...] = ()  # chat commands (`!x`) and message tags (`[!X]`)
    shortcuts: tuple[str, ...] = ()  # manifest.json message shortcut callback ids


CATEGORIES = (
    "Getting started",
    "Controlling a thread",
    "Tags you can put in a message",
    "Message shortcuts",
    "Research and answers",
    "Code and the sandbox",
    "Browsers and a desktop",
    "Making things",
    "Acting in Slack",
    "Time and automation",
    "Helpers that work in parallel",
    "Code channels",
    "Huddles",
    "Your settings",
    "Rules and safety",
    "Admin only",
)

# Tools the model uses as plumbing: nobody asks for these by name, so they have no entry.
INTERNAL_TOOLS = {
    "call_tool": "loads a deferred tool found with search_tools",
    "search_tools": "finds deferred tools",
    "echo": "a test tool",
    "skip": "ends a turn without a reply",
    "send_message": "a status line during a turn",
    "get_datetime": "the current date and time, used by other features",
    "invite_coolton_user_to_channel": "lets coolton's helper account into a channel a tool needs",
}


FEATURES: tuple[Feature, ...] = (
    # --- Getting started ---------------------------------------------------------------
    Feature(
        "talk-to-coolton", "Talking to coolton", "Getting started",
        "coolton is an AI assistant in the Hack Club Slack. DM it, @mention it in a channel, or open it "
        "from Slack's assistant panel, and ask for anything: answers, code, research, files, a hand with a task.",
        "- **DM it** for anything just for you. Every message in a DM is for coolton.\n"
        "- **@mention it in a channel.** A mention at the top of a thread makes coolton follow that thread "
        "and answer replies there (it stays quiet when people are only talking to each other). A mention "
        "in the middle of a thread gets one answer.\n"
        "- **The first time**, coolton asks you to opt in to its policy. Click the button, or join #coolton.\n"
        "- Example: `@coolton what's the difference between TCP and UDP? keep it short`",
        tip="DM coolton for anything just for you, or @mention it at the top of a thread and it'll keep "
            "answering replies there.",
    ),
    Feature(
        "web-app", "The web app", "Getting started",
        "coolton also has a web app at coolton.lily.hackclub.app: same agent, same tools, same sandbox, "
        "signed in with Hack Club Auth.",
        "- Good for long sessions, file uploads, or when you don't want to be in Slack.\n"
        "- It keeps a list of your sessions (rename or delete them), takes attachments, and has a stop "
        "button. A message sent while coolton is working steers it.\n"
        "- Turns keep running if you close the tab. Code channels are Slack only.\n"
        "- Its settings page has the same settings as coolton's App Home.",
        tip="coolton has a web app too (coolton.lily.hackclub.app) for long sessions and file uploads, with "
            "the same tools as here.",
    ),
    Feature(
        "help-command", "Command list (!help)", "Getting started",
        "`!help` shows every chat command and message tag, privately, without starting a turn.",
        "- Send `!help` in a DM or at the top level of a code channel, or `@coolton !help` anywhere else.\n"
        "- Only you see the answer, and it links back to this guide.",
        tip="Forgot a command? `!help` lists them all, and only you see it.",
        commands=("!help",),
    ),
    # --- Controlling a thread --------------------------------------------------------------
    Feature(
        "stop", "Stopping a run (!stop)", "Controlling a thread",
        "`!stop` halts everything coolton is doing in the thread right away, keeping what it already did.",
        "- Use it when coolton went the wrong way, is taking too long, or you changed your mind.\n"
        "- Works in a DM, in a code channel, or after a mention. It stops subagents too.\n"
        "- Slack's own stop button on the \"working\" indicator does the same.",
        tip="coolton heading the wrong way? `!stop` halts it right away and keeps what it already did.",
        commands=("!stop",),
    ),
    Feature(
        "status", "What's running (!status)", "Controlling a thread",
        "`!status` shows what coolton has going in the thread: a reply in progress, background subagents "
        "and commands, waits, scheduled tasks, triggers, a huddle, and your usage.",
        "- Handy when coolton went quiet and you want to know if it's still working, without interrupting it.\n"
        "- Only you see the answer. You see the text of your own work; for other people's you only see "
        "whose it is.\n"
        "- At the top level of a DM it covers every thread of the DM.",
        tip="Wondering if coolton is still on it? `!status` shows what's running in the thread without "
            "interrupting anything.",
        commands=("!status",),
    ),
    Feature(
        "btw", "Side questions (!btw)", "Controlling a thread",
        "`!btw <question>` asks a quick side question about the thread. Only you see the answer, and it "
        "doesn't steer or interrupt the work in progress.",
        "- Example, while coolton is building something: `!btw what was the error from the first build?`\n"
        "- The question and answer aren't saved to the thread, so the running work never sees them.\n"
        "- It counts toward your daily budget, one question at a time.",
        tip="Want to ask something without derailing what coolton's doing? `!btw <question>` answers just "
            "you and leaves the run alone.",
        commands=("!btw",),
    ),
    Feature(
        "steering", "Steering a run mid-way", "Controlling a thread",
        "Sending a message in a thread while coolton is working feeds it into the run in progress, instead "
        "of starting a second one.",
        "- Use it to correct course: \"actually use Python, not JS\" or \"skip the tests for now\".\n"
        "- Someone else's message is folded in too, but then the run can't use the requester's own MCP "
        "servers, so nobody borrows another person's accounts.",
        tip="You can message coolton while it's working: it reads your message and changes course "
            "without starting over.",
    ),
    Feature(
        "edits", "Editing your message", "Controlling a thread",
        "Edit a message coolton is working on and it sees the change. Edit one it answered in the last 15 "
        "minutes and you get a button to re-answer the new version.",
        "- Fixed a typo or added a detail? Just edit the message instead of sending a new one.\n"
        "- While a run is going, the edit is folded in, showing what the message said before and after.\n"
        "- After a reply, only you see the \"Re-answer with your edit?\" button.",
        tip="Made a typo? Edit your message: coolton notices, and offers to re-answer the new version.",
    ),
    Feature(
        "pins", "Thread pins (!pin)", "Controlling a thread",
        "`!pin <text>` pins a short line coolton keeps in mind every turn in that thread, even after a long "
        "thread gets summarized.",
        "- Example: `!pin use the staging database, never prod`\n"
        "- Reacting :pushpin: to your own message pins it too.\n"
        "- `!pins` lists them, `!unpin <n>` removes one. Up to 10 pins of 280 characters per thread.\n"
        "- Subagents see the pins too.",
        tip="Have a rule coolton must not forget in a long thread? `!pin <text>` keeps it in mind every turn.",
        commands=("!pin", "!pins", "!unpin"),
    ),
    Feature(
        "handoff", "Handing off a thread (!handoff)", "Controlling a thread",
        "`!handoff [goal]` carries a long thread on in a fresh one, from a short brief you check first. The "
        "thread's sandbox moves along.",
        "- Use it when a thread got long and slow, or drifted, and you want a clean start that still knows "
        "what matters.\n"
        "- You get the brief privately with Edit, Start and Cancel. Nothing is posted until you press Start.\n"
        "- Example: `!handoff finish the login page`",
        tip="Thread got long and slow? `!handoff` starts a fresh one from a short brief you check first.",
        commands=("!handoff",),
    ),
    Feature(
        "fork", "Forking a thread (!fork)", "Controlling a thread",
        "`!fork [#channel | dm] [goal]` starts a new thread from a brief of this one, and leaves this thread "
        "as it is.",
        "- Use it to try another direction, or move a side topic somewhere else.\n"
        "- The new thread can be in the same channel, in a public channel you're in, or in your DM with coolton.\n"
        "- Example: `!fork dm write up what we decided as a checklist`\n"
        "- Files in the sandbox stay with the old thread.",
        tip="Want to take this somewhere else without losing it? `!fork #channel` (or `!fork dm`) carries it "
            "on in a new thread.",
        commands=("!fork",),
    ),
    Feature(
        "follow-threads", "Joining and leaving threads", "Controlling a thread",
        "Ask coolton to leave a thread and it stops answering there until someone mentions it again; ask "
        "it to join one and it follows along.",
        "- Example: `@coolton you can leave this thread now`\n"
        "- It can leave a channel when asked, too.",
        tip="coolton too chatty in a thread? Ask it to leave, and it stays quiet there until someone "
            "mentions it again.",
        tools=("join_thread_tool", "leave_thread_tool", "leave_channel_tool"),
    ),
    Feature(
        "asides", "Messages coolton skips", "Controlling a thread",
        "Start a message with `##`, `;;` or `aside ##` and coolton ignores it completely. Start it with "
        "`<>` in a DM or followed thread and coolton skips it unless it's mentioned.",
        "- Use it to talk to other people in a thread coolton follows without it jumping in.\n"
        "- `##` messages aren't even read as commands.",
        tip="Talking to people in a thread coolton follows? Start your message with `##` and coolton "
            "skips it.",
    ),
    Feature(
        "feedback", "Feedback on replies", "Controlling a thread",
        "The thumbs up and down buttons under every reply, and asking coolton to pass feedback on, both go "
        "to Lily, who makes coolton.",
        "- A thumbs down asks for an optional comment: say what went wrong.\n"
        "- Example: `@coolton send feedback: the summary skipped half the thread`",
        tip="A reply was great or way off? The buttons under it send that to Lily, who makes coolton.",
        tools=("submit_feedback_tool",),
    ),
    # --- Tags you can put in a message ---------------------------------------------------
    Feature(
        "with-tag", "Picking a model ([!WITH:tag])", "Tags you can put in a message",
        "`[!WITH:tag]` at the start of a message forces a class of model for that one turn.",
        "- Example: `[!WITH:vision] what's in this screenshot?`\n"
        "- An unknown tag replies with the list of valid ones.",
        tip="Need a certain kind of model for one message? Start it with `[!WITH:tag]`, like "
            "`[!WITH:vision]`.",
        commands=("[!WITH",),
    ),
    Feature(
        "fast", "Quick answers ([!FAST])", "Tags you can put in a message",
        "`[!FAST]` anywhere in a message gets a quick answer instead of a carefully researched one.",
        "- By default coolton researches carefully (reading sources instead of guessing). `[!FAST]` trades "
        "that for speed, for simple questions.\n"
        "- Example: `[!FAST] how do I undo my last git commit?`",
        tip="Simple question and no time to wait? Add `[!FAST]` for a quick answer instead of careful research.",
        commands=("[!FAST",),
    ),
    Feature(
        "debug", "Timing breakdown ([!DEBUG])", "Tags you can put in a message",
        "`[!DEBUG]` anywhere in a message posts a breakdown of where the time went after the reply: model "
        "calls, tools and retries.",
        "- Useful when a reply was slow and you're curious why.",
        tip="Curious why a reply took a while? Add `[!DEBUG]` and coolton shows where the time went.",
        commands=("[!DEBUG",),
    ),
    Feature(
        "robot-check", "The are-you-a-person check", "Tags you can put in a message",
        "If coolton thinks a message was sent by a script or another bot using someone's account, it asks "
        "for a quick \"i'm not a robot\" check before answering. `[!FLAGTHIS]` lets you try it on yourself.",
        "- It isn't a ban: solve the short form and send your message again. A wrong answer just means "
        "another try.\n"
        "- `!stop` and steering still work while you're flagged.\n"
        "- Think it was a mistake? Solve it, or tell Lily.",
        tip="Curious what coolton's are-you-a-person check looks like? `[!FLAGTHIS]` in a message shows you.",
        commands=("[!FLAGTHIS",),
    ),
    # --- Message shortcuts ---------------------------------------------------------------
    Feature(
        "ask-shortcut", "Ask coolton about this (message shortcut)", "Message shortcuts",
        "On any message, open its menu (the three dots) and pick *Ask coolton about this* to ask a question "
        "about it, answered in its thread or in your DM.",
        "- Good for \"what does this error mean?\" or \"is this right?\" without copying the message.\n"
        "- A small form shows the message, a box for your question, and where to answer.\n"
        "- Answering in the thread posts who asked. Answering in your DM keeps it private.",
        tip="Puzzled by a message? Its menu has *Ask coolton about this*: ask about it without copying it "
            "anywhere.",
        shortcuts=("ask_coolton_message",),
    ),
    Feature(
        "explain-translate", "Explain or translate a message", "Message shortcuts",
        "*Explain with coolton* and *Translate with coolton* in any message's menu explain or translate it, "
        "privately in your DM.",
        "- Works in channels coolton isn't in, and nothing shows up in the original conversation.\n"
        "- Example: explain a dense technical message, or translate one in a language you don't read.",
        tip="Lost in a message full of jargon, or in another language? Its menu has *Explain with coolton* "
            "and *Translate with coolton*, answered privately.",
        shortcuts=("explain_message", "translate_message"),
    ),
    # --- Research and answers --------------------------------------------------------------
    Feature(
        "web-research", "Web research and docs", "Research and answers",
        "coolton searches the web, reads pages by link, and looks up current docs for programming libraries.",
        "- It reads sources instead of answering from memory, and says where things came from.\n"
        "- Paste a link and ask about it: `@coolton what does this PR change? <link>`\n"
        "- For a library, it can pull up-to-date docs (Context7), so answers match the current version.",
        tip="coolton searches the web and reads pages for you: paste a link and ask about it.",
        tools=("search_web_tool", "fetch_url_tool"),
    ),
    Feature(
        "slack-search", "Searching and summarizing Slack", "Research and answers",
        "coolton searches public Slack channels, reads channels and threads, summarizes a thread, and lists "
        "a channel's recent threads.",
        "- Example: `@coolton summarize this thread` or `@coolton what did people say about the new shop in #ysws?`\n"
        "- It only reads public channels (or the conversation you're in), never other people's DMs or "
        "private channels.",
        tip="Missed a long discussion? Ask coolton to summarize the thread, or search Slack for what people said.",
        tools=("search_slack_tool", "read_conversation_history_tool", "summarize_thread_tool",
               "list_channel_threads_tool"),
    ),
    Feature(
        "people", "Looking up people and channels", "Research and answers",
        "coolton looks up someone's Slack profile (pronouns, timezone, title, status), their Hackatime coding "
        "stats, whether their Hack Club identity is verified, and a channel's details.",
        "- Example: `@coolton what timezone is @someone in?` or `@coolton how much have I coded this week?`",
        tip="Ask coolton how much you've coded this week: it can read your Hackatime stats.",
        tools=("get_user_tool", "get_channel_info_tool"),
    ),
    Feature(
        "ysws", "YSWS programs and shop prices", "Research and answers",
        "coolton checks live which Hack Club YSWS (You Ship, We Ship) programs are running or coming up, and "
        "what their shops sell and for how much.",
        "- Example: `@coolton what can I get for a laptop?` or `@coolton is Phantom still open?`\n"
        "- If a shop needs a login to see, it says so instead of guessing.",
        tip="Wondering which YSWS programs are open, or what a shop item costs? Just ask coolton, it checks live.",
        tools=("ysws_lookup_tool",),
    ),
    Feature(
        "vision", "Reading images", "Research and answers",
        "coolton looks at images you attach (screenshots, photos, diagrams) and at images in its sandbox.",
        "- Example: attach a screenshot and ask `why is my layout broken?`",
        tip="Attach a screenshot of an error or a broken layout and ask coolton what's wrong.",
        tools=("analyze_image_tool", "see_image_from_sandbox"),
    ),
    Feature(
        "voice-clips", "Voice and video clips", "Research and answers",
        "Record a voice or video clip in Slack and coolton reads what it says, so you can talk to it from "
        "your phone.",
        "- It uses Slack's own transcript when there is one. Otherwise it transcribes clips up to 5 minutes "
        "(that counts toward your daily budget).\n"
        "- Only people who opted in to coolton's policy have their clips transcribed.",
        tip="On your phone? Send coolton a Slack voice clip instead of typing, and it reads what you said.",
    ),
    # --- Code and the sandbox ------------------------------------------------------------------
    Feature(
        "sandbox", "Your thread's Linux sandbox", "Code and the sandbox",
        "Every thread gets its own Linux computer (a sandbox) where coolton runs commands, writes code, and "
        "reads, edits and searches files.",
        "- It has Python, Node.js, Bun, git and more, with sudo, and installs whatever a task needs.\n"
        "- It stays with the thread across messages, so you can come back later and keep going.\n"
        "- Example: `@coolton clone my repo and get the tests passing`\n"
        "- Real secrets never go into the sandbox.",
        tip="Every thread comes with its own Linux sandbox: ask coolton to run code, clone a repo or fix tests.",
        tools=("run_linux_command", "read_sandbox_file_tool", "write_sandbox_file_tool",
               "edit_sandbox_file_tool", "search_sandbox_files_tool", "list_sandbox_files_tool"),
    ),
    Feature(
        "background-commands", "Long-running commands", "Code and the sandbox",
        "Builds, dev servers and other long commands keep running in the background, and coolton tells the "
        "thread when they finish, even after its reply.",
        "- Example: `@coolton run the full test suite and tell me when it's done`\n"
        "- A command waiting for input can be answered later.\n"
        "- Helpers coolton only needs while it works (a browser or display for screenshots) end with its reply.",
        tip="Long build or test run? coolton keeps it going in the background and posts when it finishes.",
        tools=("run_background_command_tool", "check_background_command_tool",
               "background_command_input_tool", "kill_background_command_tool"),
    ),
    Feature(
        "github", "GitHub and pull requests", "Code and the sandbox",
        "coolton clones repos, commits, pushes to its own fork and opens pull requests as its GitHub account, "
        "coolton-agent. It reads issues and PRs too.",
        "- Example: `@coolton fix the typo in the README of <repo link> and open a PR`\n"
        "- It only does on GitHub what you're allowed to do yourself: anyone can fork a public repo and open a "
        "PR, and the maintainers decide what to merge.",
        tip="Found a bug in a public repo? coolton can fix it and open a pull request for you.",
    ),
    Feature(
        "opencode", "Big coding jobs with opencode", "Code and the sandbox",
        "For big coding jobs coolton can hand the work to opencode, an open-source coding agent, inside the "
        "sandbox.",
        "- Example: `@coolton use opencode to port this script to TypeScript`",
        tip="Got a big coding job? coolton can hand it to opencode, a coding agent, in its sandbox.",
        tools=("install_opencode_tool", "run_opencode_tool"),
    ),
    Feature(
        "code-mode", "Bulk work with code mode", "Code and the sandbox",
        "For bulk jobs, coolton writes a small program that calls its own tools in a loop, like checking "
        "hundreds of channel members at once.",
        "- Example: `@coolton which members of #my-channel have a pronouns field set?`",
        tip="Need the same thing done hundreds of times? coolton can script its own tools to do it in bulk.",
        tools=("code_mode",),
    ),
    Feature(
        "data-analysis", "Data analysis (CSV, SQL)", "Code and the sandbox",
        "coolton analyzes CSVs and spreadsheets: summaries, SQL queries, charts and custom analysis code, and "
        "unpacks .tar.gz archives.",
        "- Example: attach a CSV and ask `which month had the most signups? make a chart`",
        tip="Attach a CSV and ask coolton questions about it: it can run SQL on it and make charts.",
        tools=("analyze_csv_tool", "run_sql_on_csv_tool", "run_python_data_analysis_tool", "extract_tar_gz_tool"),
    ),
    Feature(
        "files", "Files in and out", "Code and the sandbox",
        "coolton pulls your attachments (or any Slack file it may read) into its sandbox, and uploads files "
        "it makes to Bucky, Hack Club's file host, with a link.",
        "- Example: attach a zip and ask `what's in here?`, or `@coolton make me a PDF of this and send it`",
        tip="Attach files and coolton can work on them, then hand back results as a download link.",
        tools=("download_attachments_to_sandbox", "get_slack_file_tool", "upload_file_from_sandbox"),
    ),
    # --- Browsers and a desktop --------------------------------------------------------------
    Feature(
        "computer-use", "Computer use (a real desktop)", "Browsers and a desktop",
        "coolton drives a real desktop (Firefox, Chromium, LibreOffice, GIMP...) and a browser it controls "
        "from the command line, for websites and apps that need clicking around.",
        "- Example: `@coolton open this site and check if the signup form works`\n"
        "- It needs a model that can see; `[!WITH:vision]` picks one.\n"
        "- Screenshots post to the thread as it goes.",
        tip="Need something clicked through on a website? coolton can drive a real browser and desktop.",
        tools=("computer_use",),
    ),
    Feature(
        "live-stream", "Watching coolton work live", "Browsers and a desktop",
        "Ask for a live view and coolton posts a view-only stream of its desktop or browser, so you can "
        "watch it work.",
        "- Example: `@coolton let me watch while you fill in the form`",
        tip="Want to see what coolton is doing in its browser? Ask for a live stream and watch it work.",
        tools=("computer_stream_tool", "agent_browser_stream_tool", "set_sandbox_keepalive_tool"),
    ),
    Feature(
        "human-checks", "CAPTCHAs and human checks", "Browsers and a desktop",
        "coolton doesn't solve CAPTCHAs. When it hits one, it sends you a private link that controls its "
        "desktop for 5 minutes so you can click through, and then it carries on.",
        "- The link stops working when you're done or after 5 minutes.",
        tip="If coolton hits a CAPTCHA, it hands you a private link to click through it, then keeps going.",
        tools=("ask_human_for_challenge_tool",),
    ),
    Feature(
        "credentials", "Giving coolton API keys and tokens", "Browsers and a desktop",
        "When a task needs a secret (an API key, a token, a password), coolton asks for it with a message "
        "only you can see. A form takes what you enter straight into the thread's sandbox, so coolton's AI "
        "never sees the values, and they're redacted from its output.",
        "- Fill in any of them, or click \"Decline all\".\n"
        "- Anyone coolton works for in that thread can use its sandbox, so only give credentials you're "
        "fine with being used there.\n"
        "- In the web UI the form shows up right in the conversation.",
        tip="Need coolton to use an API key? It asks for it privately, so you never paste a secret into the chat.",
        tools=("request_credentials_tool",),
    ),
    # --- Making things --------------------------------------------------------------------
    Feature(
        "image-generation", "Making and editing images", "Making things",
        "coolton generates images (up to 4 at once) and edits or combines images you give it.",
        "- Example: `@coolton make a pixel-art logo of a dinosaur holding a soldering iron`\n"
        "- Example: attach a photo and say `make the sky purple`\n"
        "- You can use your own image model from App Home, or turn image generation off for yourself.",
        tip="coolton can draw: ask it for an image, or attach one and ask it to change something.",
        tools=("generate_image_tool",),
    ),
    Feature(
        "diagrams", "Diagrams (Mermaid)", "Making things",
        "coolton draws diagrams as images: flowcharts, sequence diagrams, class, state, Gantt, pie and ER "
        "diagrams.",
        "- Example: `@coolton draw a flowchart of how a request goes through my app`",
        tip="Explaining how something works? Ask coolton to draw it as a flowchart or sequence diagram.",
        tools=("render_mermaid_tool",),
    ),
    Feature(
        "cards", "Rich cards with charts", "Making things",
        "coolton can answer with a card: a title, key numbers, a sortable table, up to 2 charts, link "
        "buttons, and follow-up buttons you can click to ask the next question.",
        "- Example: `@coolton compare these 3 laptops in a table with a price chart`",
        tip="Want numbers you can read at a glance? Ask coolton for a card with a table or a chart.",
        tools=("send_card_tool",),
    ),
    Feature(
        "embeds", "Live HTML embeds and whiteboards", "Making things",
        "coolton can post a live HTML page right in the thread (a demo, a mini app, a calculator) or a shared "
        "whiteboard everyone can draw on.",
        "- Example: `@coolton make me a tip calculator I can use right here`",
        tip="coolton can post a tiny working web app or a shared whiteboard right in the thread.",
        tools=("send_html_embed_tool", "send_whiteboard_embed_tool"),
    ),
    Feature(
        "polls", "Polls", "Making things",
        "coolton posts polls with vote buttons and tallies that update live.",
        "- 2 to 10 options, single or multiple choice, named or anonymous. Whoever made it can close it.\n"
        "- Example: `@coolton make a poll: pizza, tacos or sushi for the meetup?`",
        tip="Need a quick vote? Ask coolton for a poll and it posts one with live tallies.",
        tools=("create_poll_tool", "poll_results_tool", "close_poll_tool"),
    ),
    Feature(
        "emoji", "Custom emoji", "Making things",
        "coolton adds custom Slack emoji (a new image or an alias for an existing one), and can fetch an "
        "emoji's image to remix it.",
        "- Example: `@coolton make a :blobcat: but wearing sunglasses and add it as :blobcat-cool:`",
        tip="Want a new custom emoji? coolton can make or remix one and add it to Slack.",
        tools=("upload_emoji_tool", "get_emoji_image_tool"),
    ),
    Feature(
        "websites", "Deploying websites", "Making things",
        "coolton builds websites and deploys them to Cloudflare with no account needed. You get a link plus a "
        "claim link to keep it (claim it within about an hour).",
        "- Example: `@coolton make a one-page site for my hackathon team and deploy it`",
        tip="coolton can build a website and put it online for you, no account needed.",
    ),
    Feature(
        "slack-bots", "Building Slack bots", "Making things",
        "coolton creates a Slack app for you, catches its token when you install it, deploys it to Cloudflare "
        "Workers and updates its settings. The bot is yours.",
        "- Example: `@coolton make me a Slack bot that answers /dice with a random number`",
        tip="Want your own Slack bot? coolton can create it, deploy it and hand it over to you.",
        tools=("create_slack_bot_tool", "check_bot_install_status_tool", "register_bot_tokens_tool",
               "wrangler_bot_deploy_tool", "update_slack_bot_manifest_tool"),
    ),
    Feature(
        "email", "Email", "Making things",
        "coolton has its own email inbox (coolton@agentmail.to) and can make more. It reads, lists and sends "
        "email.",
        "- Example: `@coolton sign up for this newsletter with your inbox and tell me what the first issue says`",
        tip="coolton has its own email address: it can sign up for things, read mail and send it for you.",
        tools=("agentmail_create_inbox", "agentmail_list_inboxes", "agentmail_list_messages",
               "agentmail_read_message", "agentmail_send_email"),
    ),
    Feature(
        "speech-gifs", "Speech and GIF skills", "Making things",
        "coolton turns text into speech, transcribes audio, and makes 67ify-style animated GIFs.",
        "- Example: `@coolton read this paragraph out loud as an mp3`",
        tip="coolton can turn text into speech, transcribe audio files, and make animated GIFs.",
    ),
    # --- Acting in Slack ----------------------------------------------------------------------
    Feature(
        "slack-actions", "Acting in Slack for you", "Acting in Slack",
        "coolton posts messages to other channels, threads or DMs, schedules messages, reacts, pins, makes "
        "channels, and creates and edits canvases and lists.",
        "- Example: `@coolton post a summary of this thread in #my-team` or `@coolton make a canvas with our plan`\n"
        "- Every message it posts for you ends with \"(sent from @you)\", so people know who asked.\n"
        "- It only does what you could do yourself, and never pings @here, @channel or a group.",
        tip="coolton can post, react, make canvases and lists, and set up channels in Slack for you.",
        tools=("post_message_tool", "chat_postMessage", "slack_api_call", "slack_api_call_as_bot_tool",
               "add_emoji_reaction", "remove_reaction_tool"),
    ),
    # --- Time and automation ---------------------------------------------------------------
    Feature(
        "reminders", "Reminders", "Time and automation",
        "coolton DMs you a reminder at the time you ask, up to 120 days out.",
        "- Example: `@coolton remind me tomorrow at 5pm to submit my project`\n"
        "- Your pending reminders are in coolton's App Home, where you can cancel them.",
        tip="Ask coolton to remind you about something, and it DMs you at that time.",
        tools=("schedule_reminder_tool",),
    ),
    Feature(
        "scheduled-tasks", "Scheduled tasks", "Time and automation",
        "A scheduled task is a prompt coolton runs on a schedule, in the thread or channel where you made it, "
        "like a daily summary or a weekly check.",
        "- Example: `@coolton every weekday at 9am, post the top Hacker News stories here`\n"
        "- *Quiet* tasks post nothing when there's nothing new, good for \"tell me if X changes\".\n"
        "- A task can end itself once a condition holds (\"until the deploy has finished\") and expire after "
        "some days.\n"
        "- At least 30 minutes apart. Pause, resume, run now or delete them from App Home or by asking.",
        tip="Want something done every day or week? Ask coolton to schedule it, like a daily summary at 9am.",
        tools=("create_scheduled_task_tool", "list_scheduled_tasks_tool", "pause_scheduled_task_tool",
               "resume_scheduled_task_tool", "delete_scheduled_task_tool", "complete_scheduled_task_tool"),
    ),
    Feature(
        "wait", "Waiting and checking back", "Time and automation",
        "coolton can pause a conversation for up to 6 hours and pick it back up with everything it knew, for "
        "things like waiting on a deploy or CI.",
        "- Example: `@coolton check back in 20 minutes and tell me if CI passed`",
        tip="Waiting on CI or a deploy? Ask coolton to check back later, and it picks the thread up by itself.",
        tools=("wait_tool",),
    ),
    Feature(
        "triggers", "Reply and reaction triggers", "Time and automation",
        "A trigger runs a prompt once a message gets a number of replies or reactions.",
        "- Example: `@coolton when this message gets 10 :+1:, open the PR`\n"
        "- It fires once, in the thread where you set it up, and expires after 30 days.",
        tip="Want coolton to act once a message gets enough votes? Set a trigger, like \"when this gets 10 :+1:\".",
        tools=("create_trigger_tool", "list_triggers_tool", "cancel_trigger_tool"),
    ),
    Feature(
        "channel-watches", "Channel watches", "Time and automation",
        "A channel watch keeps an eye on a whole channel and runs a prompt each time a message matches: from "
        "certain people, with certain words, or getting a certain emoji.",
        "- Example: `@coolton whenever someone posts about a bug in #my-project, summarize it here`\n"
        "- An optional yes/no check (\"is this a bug report?\") filters messages first.\n"
        "- At most a few times an hour, for 30 days. coolton has to be in the channel.",
        tip="Want coolton to keep an eye on a channel? Set up a channel watch, like \"tell me whenever "
            "someone reports a bug in #my-project\".",
        tools=("create_channel_watch_tool",),
    ),
    # --- Helpers that work in parallel ---------------------------------------------------------
    Feature(
        "subagents", "Subagents (parallel helpers)", "Helpers that work in parallel",
        "For big questions coolton splits the work between up to 6 subagents running at the same time, then "
        "writes the answer from their reports.",
        "- Example: `@coolton compare these 5 libraries, look into each one properly`\n"
        "- Each subagent hands back a short report, and coolton can open its full transcript when it needs "
        "the details.",
        tip="Got a big research question? coolton can split it between several helpers working at once.",
        tools=("delegate_to_subagent", "delegate_to_subagents", "read_subagent_transcript"),
    ),
    Feature(
        "background-subagents", "Background subagents", "Helpers that work in parallel",
        "coolton can start a subagent in the background and answer you right away; the result lands in the "
        "thread when it's done.",
        "- Example: `@coolton dig into why the build is slow in the background, I'll keep working`\n"
        "- Up to 3 per thread. A restart of coolton loses one still running.",
        tip="Don't want to wait on a long job? Ask coolton to do it in the background and keep chatting.",
        tools=("start_background_subagent",),
    ),
    # --- Code channels ------------------------------------------------------------------------
    Feature(
        "code-channels", "Code channels", "Code channels",
        "A code channel is a Slack channel for one coding task with coolton, with tabs for a plan, a diff, a "
        "pull request, a web page or a working Block Kit view.",
        "- Start one by asking coolton (`@coolton make a code channel for this`), or from Slack's code "
        "channel create menu by picking *coolton code channels*.\n"
        "- Every top-level message there is one ongoing conversation with coolton.\n"
        "- It can pin a context bar (repo, branch, PR, CI), add its own slash commands like `/run-tests`, "
        "rename the channel, and archive it with a summary when you're done.",
        tip="Working on a real coding task? Ask coolton for a code channel, or pick *coolton code channels* "
            "in Slack's code channel menu.",
        tools=("create_code_channel_tool", "code_channel_create_view_tool", "block_kit_validate_tool",
               "code_channel_list_views_tool", "code_channel_remove_view_tool", "code_channel_read_view_tool",
               "code_channel_read_canvas_tool", "code_channel_context_bar_tool", "code_channel_status_tool",
               "code_channel_resource_tool", "code_channel_commands_tool", "code_channel_rename_tool",
               "code_channel_archive_tool"),
    ),
    Feature(
        "pr-follow-ups", "PR follow-ups", "Code channels",
        "Once a code channel has a pull request tab, CI results, reviews and comments on that PR come back to "
        "the channel by themselves, and coolton can act on them.",
        "- A failing check wakes coolton with the failing log, so it can fix it.\n"
        "- Reviews and comments from the repo's own people wake it too; anyone else's are only linked.\n"
        "- The channel's PR status moves with the PR (draft, open, blocked, merged, closed).",
        tip="In a code channel, coolton follows its pull request: failing CI and reviews come back so it can fix them.",
        tools=("code_channel_pr_status_tool",),
    ),
    Feature(
        "pr-review", "Pull request reviews", "Code channels",
        "Ask coolton to review a GitHub pull request and it reads it with several checks in parallel "
        "(correctness, security, edge cases), verifies what they found, and posts only real problems with "
        "file and line links.",
        "- Example: `@coolton review <PR link>`\n"
        "- It never approves, comments on GitHub or merges.",
        tip="Want a second pair of eyes on a pull request? Ask coolton to review it.",
    ),
    # --- Huddles ------------------------------------------------------------------------------
    Feature(
        "huddles", "coolton in huddles", "Huddles",
        "coolton can join a Slack huddle, listen, and talk back out loud when someone talks to it. Typed "
        "messages in the huddle's thread work too.",
        "- Example: `@coolton join the huddle`. For a huddle that's already going, someone there clicks "
        "\"Let coolton join\" first. With no huddle going, it starts one.\n"
        "- Real work (searching, code, the computer) runs in the background while it keeps talking, and it "
        "shows its screen as its video when it uses the computer. That work can't set up scheduled "
        "tasks, triggers or watches, or change anyone's tasks, polls or bots: ask in a thread for those.\n"
        "- `!kick-coolton` in the huddle's thread makes it leave at once.",
        tip="In a huddle? Ask coolton to join: it listens, answers out loud, and can look things up while you talk.",
        tools=("join_huddle_tool", "leave_huddle_tool"),
        commands=("!kick-coolton",),
    ),
    Feature(
        "huddle-notes", "Huddle notes", "Huddles",
        "When coolton leaves a huddle, it writes a notes canvas (who spoke, a summary, decisions, action items) "
        "and links it in the huddle's thread.",
        "- Only for calls over 2 minutes with enough talking.\n"
        "- `!no-notes` in the huddle's thread means no notes for that call.\n"
        "- Who said what is a best guess, so names in the notes are plain text, never pings.",
        tip="Had coolton in a huddle? When it leaves, it posts notes with decisions and action items "
            "(`!no-notes` skips them).",
        commands=("!no-notes",),
    ),
    Feature(
        "huddlefm", "HuddleFM DJ", "Huddles",
        "coolton can DJ a HuddleFM listening session (queue songs, skip, pause, volume) once the session's "
        "host approves. That's a separate music bot; coolton doesn't join the call for it.",
        "- Example: `@coolton queue some lo-fi on HuddleFM`",
        tip="Listening to music on HuddleFM? Ask coolton to DJ: queue, skip and change the volume.",
        tools=("huddlefm_request_control_tool", "huddlefm_command_tool"),
    ),
    # --- Your settings ------------------------------------------------------------------------
    Feature(
        "custom-instructions", "Custom instructions", "Your settings",
        "Tell coolton how to talk to you, once, and it follows that in every conversation with you, in Slack "
        "and the web app.",
        "- Set them in coolton's App Home (its Home tab) or the web app's settings.\n"
        "- Example: \"I'm learning Rust, explain things simply and show code.\"",
        tip="Want coolton to always answer a certain way? Set custom instructions in its App Home.",
    ),
    Feature(
        "byok", "Your own models (BYOK)", "Your settings",
        "Bring your own model endpoint (any OpenAI-compatible API) in App Home, for text and for images. "
        "coolton tries it first for your turns, and those turns don't count toward your daily budget.",
        "- Pick a default text model and image model, or turn image generation off.\n"
        "- App Home also has *Clear Fallback Cache*, which makes coolton re-test which shared model to try first.",
        tip="Have your own AI API key? Add it in coolton's App Home: your turns use it and skip the daily budget.",
    ),
    Feature(
        "mcp-servers", "Your own MCP servers", "Your settings",
        "Connect your own MCP servers (Notion, Linear and others) in App Home, up to 5, and coolton can use "
        "their tools in your conversations.",
        "- Only your own turns use them, and someone else stepping into your turn can't.",
        tip="Use Notion, Linear or another tool with an MCP server? Connect it in App Home and coolton can use it for you.",
    ),
    Feature(
        "connections", "Checking connections (!connections)", "Your settings",
        "`!connections` shows your MCP servers and model endpoints with their status, privately.",
        "- Use it when a tool you connected isn't working.",
        tip="Is your connected MCP server or model working? `!connections` shows their status.",
        commands=("!connections",),
    ),
    Feature(
        "thinking-trace", "Thinking trace style", "Your settings",
        "Choose how coolton shows its work while it runs: detailed (every step with its output) or compact "
        "(a few named steps, one line per action).",
        "- Set it in App Home or the web app's settings.",
        tip="Finding coolton's progress card too busy? Switch the thinking trace to compact in App Home.",
    ),
    Feature(
        "usage-tips", "Usage tips under replies", "Your settings",
        "A short tip under coolton's replies points out a feature you might not know, with a link to its "
        "section in this guide.",
        "- Don't want them? Turn tips off in App Home or the web app's settings.",
        tip="Don't want these tips? Turn them off in coolton's App Home.",
    ),
    Feature(
        "usage-budget", "Daily usage budget (!usage)", "Your settings",
        "Everyone gets a daily budget of model use, sandbox time and voice clip transcription, so coolton "
        "stays free for everyone. `!usage` shows yours.",
        "- It resets at midnight UTC. Turns on your own model (BYOK) don't count.\n"
        "- Once it's used up, only your own model answers, and only turns you start yourself without "
        "`[!WITH:...]`; automatic runs for you wait until it resets.\n"
        "- It's also in App Home and the web app's settings.",
        tip="Curious how much of today's coolton budget you've used? `!usage` tells you.",
        commands=("!usage",),
    ),
    Feature(
        "skills", "Skills (reusable playbooks)", "Your settings",
        "Skills are playbooks coolton follows for certain jobs, like deploying a site or reviewing a YSWS "
        "project. It can create new ones and install them from the skills.sh marketplace.",
        "- Example: `@coolton turn what we just did into a skill`\n"
        "- Skills are shared by everyone, so Lily approves new or changed ones first.",
        tip="Do the same kind of task often? Ask coolton to save how it did it as a skill.",
        tools=("create_skill", "install_skill", "rename_skill", "update_skill", "delete_skill"),
    ),
    Feature(
        "kevinton", "kevinton, the self-improving part", "Your settings",
        "After every turn a quiet background helper, kevinton, decides whether the turn is worth saving as a "
        "skill and spots bugs in coolton's own code, which it fixes in a pull request for Lily.",
        "- It never replies in threads, and if it fails your answer isn't affected. It works without your "
        "admin rights or personal MCP servers, and its skill changes wait for the maintainer's review.",
        tip="coolton improves itself: after a turn, kevinton may save a new skill or open a fix for its own bugs.",
    ),
    # --- Rules and safety ---------------------------------------------------------------------
    Feature(
        "rfc-tags", "RFC 2i agent rule tags (!rfc)", "Rules and safety",
        "Channel owners can limit AI agents with tags in the channel topic or description, and coolton follows "
        "them. `!rfc` shows the tags it found in a channel and what they stop it doing.",
        "- `!--no-agents-as-members--!`: coolton leaves and stays out.\n"
        "- `!--no-agent-reads--!`: coolton doesn't read the channel's messages (beyond the thread it was asked in).\n"
        "- `!--no-agent-thread-subscriptions--!`: coolton doesn't follow threads there.\n"
        "- `!--no-agents--!`: all three.",
        tip="Run a channel and want limits on AI agents? Put an RFC 2i tag in its topic; `!rfc` shows what applies.",
        commands=("!rfc",),
    ),
    Feature(
        "safety", "Safety rules and the policy", "Rules and safety",
        "Everyone opts in to coolton's policy before using it. The short version: nothing NSFW, no spam, no "
        "using coolton for things you aren't allowed to do yourself, no scripts talking to it, and report "
        "security holes to Lily.",
        "- coolton only reads public channels for you, marks every message it posts for you with who asked, "
        "and never pings groups.\n"
        "- Abuse and security holes are reported to Lily. Breaking the rules can get you banned.\n"
        "- Leaving #coolton or opting out in App Home takes your consent back.",
        tip="coolton marks everything it posts for you with \"(sent from @you)\", so ask for what you'd post yourself.",
        tools=("report_abuse_tool",),
    ),
    # --- Admin only ---------------------------------------------------------------------------
    Feature(
        "admin-tools", "Admin tools", "Admin only",
        "A few controls only coolton's admins can use.",
        "- `!ban <@person> [reason] [!duration 7d]` and `!unban <@person>`.\n"
        "- `!threadrip [link]` deletes every message coolton posted in a thread.\n"
        "- `[!DONTFLAGTHIS]` skips the are-you-a-person check for one message, for testing.\n"
        "- App Home buttons to test providers and to resync this guide.",
        admin_only=True,
        commands=("!ban", "!unban", "!threadrip", "[!DONTFLAGTHIS"),
    ),
    Feature(
        "maintenance", "Weekly maintenance run", "Admin only",
        "Once a week a coolton agent looks after coolton itself and opens pull requests for what it finds.",
        "- Every Monday at 15:00 UTC (later if HCAI is down: it waits until HCAI is up), in the maintainer's "
        "DM: it checks every provider for newer and retired models, reads all feedback and the week's "
        "conversations to find and fix what went wrong, and checks the Python packages for updates and "
        "vulnerabilities.\n"
        "- Only this run can read feedback and conversation logs; nothing it reads goes into its pull "
        "requests. It never merges. Writing in its thread continues it.\n"
        "- Since it reads what anyone could have written, it (and your turns in its thread) acts without "
        "your admin rights or personal MCP servers, and its skill changes wait for your review.\n"
        "- App Home's \"Run maintenance now\" starts one early.",
        admin_only=True,
        tools=tuple(sorted(("maintenance_read_feedback", "maintenance_list_conversations", "maintenance_read_conversation",
                            "maintenance_provider_probes", "maintenance_provider_models", "maintenance_try_model"))),
    ),
)

BY_ID = {f.id: f for f in FEATURES}


def tip_features() -> list[Feature]:
    """The features a usage tip may advertise."""
    return [f for f in FEATURES if f.tip and not f.admin_only]


# --- rendering ---------------------------------------------------------------------------

def _section(feature: Feature) -> str:
    return f"## {feature.title}\n{feature.summary}\n\n{feature.body}\n"


def render_canvas() -> str:
    """The guide canvas's whole Markdown: an intro, then one `#` per category and one `##`
    per feature (the header text is how agent.feature_guide_canvas finds each section)."""
    parts = [
        "Everything coolton can do, in one place. Each section says what a feature is, why you'd use "
        "it and how. Mention coolton in a thread or DM it to try any of them. `!help` lists the "
        "commands, and coolton's App Home (its Home tab) has your settings.\n\n"
        "This page is kept in sync with coolton's code automatically, so it's always current.\n"
    ]
    for category in CATEGORIES:
        features = [f for f in FEATURES if f.category == category]
        if not features:
            continue
        parts.append(f"# {category}\n")
        parts.extend(_section(f) for f in features)
    return "\n".join(parts)


def canvas_hash(markdown: str | None = None) -> str:
    return hashlib.sha256((markdown if markdown is not None else render_canvas()).encode()).hexdigest()


SKILL_PATH = Path(__file__).resolve().parent.parent / "skills" / "about-coolton" / "SKILL.md"
SKILL_START = "<!-- feature-guide:start (generated by `python -m agent.feature_guide --write-skill`; edit agent/feature_guide.py, not this block) -->"
SKILL_END = "<!-- feature-guide:end -->"


def render_skill_block() -> str:
    """The about-coolton skill's feature list: every feature, by category, in the words
    of its canvas section."""
    lines = [
        SKILL_START,
        "## Every feature, by category",
        "",
        f"This is the same list as the public feature guide canvas, \"{CANVAS_TITLE}\" (shared in "
        "#coolton). Its link is at the end of `!help` and in coolton's App Home, and every usage tip under "
        "a reply links to its feature's section. When someone wants to read about a feature, point them "
        "there.",
    ]
    for category in CATEGORIES:
        features = [f for f in FEATURES if f.category == category]
        if not features:
            continue
        lines += ["", f"### {category}"]
        for f in features:
            body = " ".join(line.removeprefix("- ").strip() for line in f.body.splitlines() if line.strip())
            lines.append(f"- **{f.title}**: {f.summary} {body}")
    lines.append(SKILL_END)
    return "\n".join(lines)


def skill_with_block(text: str) -> str:
    """`text` (the skill file) with its generated block replaced, or appended if missing."""
    block = render_skill_block()
    pattern = re.compile(re.escape(SKILL_START.split(" (")[0]) + r".*?" + re.escape(SKILL_END), re.DOTALL)
    if pattern.search(text):
        return pattern.sub(lambda _: block, text, count=1)
    return text.rstrip("\n") + "\n\n" + block + "\n"


def main(argv: list[str]) -> int:
    if argv[:1] == ["--write-skill"]:
        text = SKILL_PATH.read_text()
        updated = skill_with_block(text)
        if updated != text:
            SKILL_PATH.write_text(updated)
            print(f"updated {SKILL_PATH}")
        else:
            print("skill already up to date")
        return 0
    if argv[:1] == ["--canvas"]:
        print(render_canvas())
        return 0
    print("usage: python -m agent.feature_guide --write-skill | --canvas")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
