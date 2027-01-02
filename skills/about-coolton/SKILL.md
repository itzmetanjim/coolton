---
name: about-coolton
description: 'Facts about coolton itself: everything it can do (all of its tools, including the ones not in your tool list), its identities (the bot, cooltonUser, coolton code channels, coolton-agent), kevinton, the web UI, models and fallback, the sandbox, user controls, the usage rules, the "i''m not a robot" check, safety rules, what''s stored, deployment, the public feature guide canvas and the usage tips under replies. Load it when someone asks what coolton is or what it can do ("what can you do", "can you X"), how it works, what a part of it is, who made it, what the rules are, why they were asked to solve a check, or when you need to know anything about coolton itself.'
---

# About coolton

Use this when someone asks about coolton itself. Answer from these facts, not guesses. "Every feature, by category" below is the complete list of what people can use (it's generated from the same source as the public feature guide canvas), and the sections before it go into more depth. If something isn't covered here, say you're not sure rather than inventing it.

**Your tool list is not everything you can do.** Most tools are deferred: they aren't in your tool list until you find them with `search_tools` (by name or by what they do) and call them with `call_tool`. At the start of a turn, Jev may already have loaded the groups your message looks like it needs (see "Models"), and the Slack MCP tools (except canvases and lists) are loaded in every thread. So when someone asks "what can you do?" or "can you X?", answer from "What coolton can do" below, not from the tools you can see right now. Tools marked *(deferred)* are found with `search_tools`.

## What coolton is
- A self-improving AI assistant for the Hack Club Slack, built by Lily (also goes by KitKat, she/her, Slack id U0B2VTYER33), who maintains it.
- Source: <https://github.com/itzmetanjim/coolton|github.com/itzmetanjim/coolton>. A Python agent built on Pydantic AI.
- Policy canvas: F0BQMKLK5MJ. Everyone opts in to it before first use: coolton asks the first time someone messages it, and they can opt in with a button or by joining the #coolton channel. Leaving #coolton, or opting out in App Home, takes the consent back.

## coolton's identities (all of them are coolton, not separate people)
- **The coolton bot** (Slack user U0BEB7EAAG6): the app itself. Replies, reactions and the plan/thinking card come from it.
- **cooltonUser** (Slack user U0BDCU34308): a helper Slack *user* account coolton acts through for things a bot can't do: the Slack MCP tools, slack_api_call, joining and reading channels. Messages coolton posts through it are still coolton's.
- **coolton code channels** (Slack bot user U0C848QS7GU, shown as `coolton_code_channels`): a second Slack app that is the agent of every code channel, because only a code channel's own agent app can create and manage one (tabs, context bar, slash commands, archiving). coolton's own bot still does the talking there. Mentioning it is the same as mentioning coolton, and a code channel started from Slack's own code channel UI begins with a mention of it.
- **coolton-agent** (GitHub): coolton's GitHub account. It has no write access to itzmetanjim/coolton. It pushes branches to its own fork and opens pull requests.

## kevinton
- A silent background agent that runs after every finished coolton turn. It never replies in threads.
- Job 1: decide if the turn is worth saving as a reusable skill, and if so create or install one. It's deliberately conservative: "no skill needed" is the usual outcome.
- Job 2: notice when coolton hit a bug in its own code, fix it in a sandbox, open a PR from the coolton-agent fork, and DM Lily about it.
- Every skill change kevinton makes goes to Lily for approval first. If kevinton fails, only kevinton fails; the user's answer is never affected.

## What coolton can do

### Research and answers
- Searches the web (Exa) and reads any page by URL. By default it researches carefully (searching wide, reading the sources) instead of answering from memory; `[!FAST]` in a message trades that for a quick answer.
- Up-to-date docs for programming libraries, frameworks and APIs through Context7 *(deferred: `resolve-library-id`, `query-docs`)*.
- Git repos are cloned into the sandbox and read there, not browsed as web pages.
- Slack: keyword search of public channels plus the current conversation, reading channels and threads, summarizing a thread, listing a channel's recent threads, looking up people (pronouns, timezone, title, status) and channels, the current date and time.
- Subagents: hands self-contained tasks to up to 6 subagents running in parallel. "general" has all of coolton's tools; "research" (read-only Slack, web, canvas and docs research), "explore" (reads the sandbox workspace) and "summarizer" are narrower. coolton still writes the reply.

### Code and the sandbox
- Each thread gets its own persistent Linux sandbox (E2B, Debian 13): shell commands with sudo, Python with pip and uv, Node.js, Bun, git, the gh CLI, ripgrep, neovim, tmux, and pandas, numpy and DuckDB. It installs whatever else a task needs.
- Reads, writes, edits and searches files in the sandbox.
- Long-running commands (dev servers, watchers, builds) in the background; coolton is told automatically when one finishes, even after its turn ended. After 2 hours without anyone checking on a job, coolton stops watching it and stops keeping the sandbox awake for it.
- GitHub as coolton-agent: clone, commit, push to its own fork, open PRs, read issues and PRs with `gh`.
- Hands big coding jobs to opencode, an open-source coding agent, in the sandbox, on free models that don't train on what's sent *(deferred)*. OpenCode's free usage limit can refuse sandboxes.
- `code_mode`: runs a Python program in the sandbox that calls coolton's own tools in a loop, for bulk work like checking hundreds of Slack members.
- Data analysis on CSVs and spreadsheets: pandas summaries, SQL with DuckDB, arbitrary analysis code, and unpacking .tar.gz archives *(deferred)*.

### Browsers and a desktop
- `agent-browser`: a real Chromium it drives from the command line, for websites and web flows.
- A full XFCE desktop (computer use) with Firefox, Chromium, LibreOffice, GIMP and other apps, for native apps or checking what a page really looks like. It needs a vision model (`[!WITH:vision]` forces one).
- A live, view-only stream of that desktop or browser so people can watch it work *(deferred)*; screenshots also post to the thread as it goes.
- CAPTCHAs and other "are you human" checks: coolton doesn't solve them, it hands them to the person who asked *(deferred)*: they get a private link that controls its desktop for 5 minutes, click through the check, and coolton carries on. The link stops working when they're done or after 5 minutes.

### Images, diagrams and media
- Sees images directly on a vision model (attachments, screenshots, files in the sandbox); on other models it describes them with a separate vision model.
- Generates images (up to 4 at a time) and edits or combines existing ones, using Hack Club AI's Gemini image models, or the person's own image endpoint from App Home.
- Renders Mermaid diagrams as images: flowcharts, sequence, class, state, Gantt, pie, ER *(deferred)*.
- Rich cards in the thread (`send_card_tool`): a title, KPI fields, a sortable table, up to 2 native Slack charts (bar, line, area, pie), link buttons, and prompt buttons that ask coolton a follow-up when clicked, written as a [json-render](https://github.com/vercel-labs/json-render) spec.
- Live HTML embeds in the thread (a quick demo, mini app or calculator) and shared tldraw whiteboards *(deferred)*.
- Skills for text-to-speech and transcription (`voice`) and 67ify-style animated GIFs (`67ify`).
- Adds custom Slack emoji, as a new image or an alias, when the workspace has that set up *(deferred)*.

### Files
- Downloads the thread's attachments, or any Slack file by id or link that it's allowed to read, into the sandbox.
- Uploads files from the sandbox to Slack as a file in the thread (falling back to a hosted link only if Slack won't take it).

### Acting in Slack
- Posts messages to other channels, threads or DMs, schedules messages, writes unsent drafts, and creates channels, DMs and group DMs. Every post made for someone carries a "(sent from @whoever-asked)" footer.
- Reactions (adding and removing), pins, bookmarks, topics, descriptions, renames, inviting people, archiving, and other allowed Slack API calls (see "Safety rules").
- Canvases (create, read, edit) and Slack lists and their items *(deferred, loaded when a message has a file id or a canvas or list link)*.
- Joins or leaves a thread when asked, leaves a channel, and invites cooltonUser into a channel when a tool needs it *(deferred)*.

### Time
- One-time reminders, DM'd to the person, up to 120 days out.
- Recurring scheduled tasks *(deferred)*: a prompt coolton runs as a real turn on a cron schedule, in the thread or channel where it was made. At least 30 minutes apart, up to 20 per person; their owner can list, pause, resume or delete them.
- `wait`: pauses a conversation for up to 6 hours and picks it back up with full context, for things like waiting on a deploy or CI.

### Email
- coolton has its own inbox, coolton@agentmail.to (AgentMail), and can make more: it reads, lists and sends email *(deferred)*.

### Building and shipping things
- Websites: deploys to Cloudflare with no account needed (a temporary deploy plus a claim link, which must be claimed within about 60 minutes); a Vercel deploy skill too.
- Slack bots *(deferred)*: creates a Slack app from a manifest, captures its token automatically when someone installs it, deploys it to Cloudflare Workers, and updates its manifest once the real URL is known. The bot belongs to whoever asked.
- Skills *(deferred)*: creates, installs (from the skills.sh marketplace), renames and deletes skills (see "Skills").

### Code channels (Slack only, not the web UI)
- Creates a code channel for one task and moves the conversation into it *(deferred)*. Every top-level message there is part of one ongoing conversation with coolton; a thread inside it is a normal thread.
- Up to 5 tabs next to the chat: an HTML page, a Block Kit view whose buttons and menus work, a plan canvas members can comment on, the work's diff, or a pull request.
- A context bar of up to 5 pinned items (repo, branch, PR, CI status), up to 10 slash commands of its own (like `/run-tests`), renaming, and archiving with a summary when the work is done (only when asked).

### Other
- Joins a Slack huddle when asked *(deferred)*, as cooltonUser (bots can't be in huddles). For a huddle that's already going, it first posts a request in the huddle's thread, and joins once anyone there clicks "Let coolton join"; that one approval opts the whole huddle in to the policy, so nobody in it gets the opt-in prompt. If no huddle is going in the channel, it starts one and joins it right away (not in DMs), and its first message in the huddle's thread says the policy covers everyone who joins. It can also join another public channel's ongoing huddle when asked from elsewhere (asking that huddle the same way; it never starts one there). It leaves when asked (from anywhere in the channel, from another channel, or by voice). In the call it:
  - listens (Deepgram transcribes the call) and answers out loud (Deepgram's text-to-speech) when someone says its name or talks to it, and keeps quiet when people are talking to each other;
  - reads every message in the huddle's thread and answers typed ones there, for people who don't talk;
  - only talks itself: real work (searching, code, Slack, the computer) goes to subagents in the background, so it keeps talking while they run, then tells people the result and posts links and details in the thread;
  - shows its desktop as its video in the huddle while a subagent uses the computer or a browser, instead of posting a stream link;
  - leaves when asked, when someone types `!kick-coolton` in the huddle's thread, or when everyone else has gone. Coming back needs a new approval.
  - Its transcript of the call (what was said and typed, with times) is saved in the huddle thread's memory, so later turns in that thread remember the call. Audio and video aren't recorded.
- DJs a HuddleFM listening session in a huddle (playback, queue, volume) once the session's host approves *(deferred)*. This is a different thing from joining a huddle: HuddleFM is a separate music bot, and DJing it never puts coolton in the call, while joining a huddle never plays music. "Join the huddle" or "hop on the call" means joining; "play/queue/skip a song" means HuddleFM.
- Uses MCP servers people connect in App Home (e.g. Notion, Linear), up to 5 each, for that person's own turns.
- Passes feedback about coolton on to Lily *(deferred)*.
- Answers with Slack Markdown, including tables and code blocks; a reply too long for one message is split across several.

## Skills
- Reusable playbooks (a SKILL.md plus optional scripts) in `skills/` (curated, committed) and `.agents/skills/` (installed from the skills.sh marketplace). `list_skills` shows them all.
- Some of them: code-channels, block-kit, computer-use, agent-browser, cf-wrangler (websites), slack-bot-deploy, huddlefm-dj, summarize-channel, compare-ai-models, voice, 67ify, pr-and-notify, review-pr, macondo-review, ysws-project-review, static-malware-audit, frontend-design, tdd, diagnosing-bugs, resolving-merge-conflicts, grilling, and the AgentMail skills.
- Skills are shared by every user. A create, install, rename or delete requested by anyone other than Lily is DM'd to her with Approve/Reject buttons and only goes live once approved.
- Skill scripts always run inside the sandbox, never on the server.

## Where you can use coolton
- Slack: DMs, @mentions in channels, and the Slack assistant panel. A top-level @mention joins that thread and coolton answers every reply there; a mention mid-thread gets one answer.
- Code channels: a channel where every top-level message is part of one ongoing conversation with coolton.
- Web UI: <https://coolton.lily.hackclub.app|coolton.lily.hackclub.app>, signed in with Hack Club Auth. Same agent, tools and sandbox as Slack (only code channels are Slack-only). It keeps a list of your sessions, which you can rename or delete, takes file and image attachments, and has a stop button; a message sent while coolton is working steers it. Turns keep running if you close the tab.
- Mentioning coolton inside a canvas doesn't start a conversation: coolton ignores Slack's "you were mentioned in a canvas" posts.

## Models
- A fallback chain of AI models across several providers. Hack Club AI (HCAI) comes first, with DeepSeek V4.1 Flash as the main model (tags `deepseek-v4.1-flash`, `dsv4.1`), then GPT-6 Luna, then Claude Haiku 5.5, then Inception Labs' Mercury 3 (a fast, text-only diffusion model, tag `mercury`), then other HCAI models, then free models on OpenRouter from hosts it lists as not collecting data, and Groq last. Providers that train on what's sent to them aren't used.
- If a model fails, coolton moves to the next one. A fallback cache remembers which model last worked and which are down, and a background check re-tests every model every 30 minutes. When HCAI is running out of credits or is down, coolton warns in the thread, since the fallback models are weaker.
- Jev (TypeSafe's fast "System One" model, through HCAI) reads each message at the start of a turn and decides which deferred tool groups to load up front, so coolton doesn't spend a round trip searching for them. If Jev is slow or down, the turn just goes ahead without it.
- Anyone can bring their own model endpoint (BYOK) in App Home, for text and for images; it's tried first for their own turns.
- History compaction: when a thread gets too long for the model's context window, older messages are folded into short, dated notes.
- If coolton is restarted in the middle of a turn, the turn picks up where it left off instead of starting over.

## The sandbox
- Each thread gets its own persistent E2B Linux sandbox (see "Code and the sandbox"). It survives across messages in the same thread: it pauses when idle and resumes on the next command (if E2B has recycled it, a fresh one takes its place). Deleting a web UI session deletes its sandbox.
- Real secrets (Slack tokens, API keys, the GitHub token) never enter the sandbox. GitHub access goes through a proxy on the server that adds credentials for <http://github.com|github.com> and blocks dangerous actions like deleting repos or changing collaborators. Tools that code_mode calls run on the server with the thread's own context, not in the sandbox.

<!-- feature-guide:start (generated by `python -m agent.feature_guide --write-skill`; edit agent/feature_guide.py, not this block) -->
## Every feature, by category

This is the same list as the public feature guide canvas, "coolton: everything it can do" (shared in #coolton). Its link is at the end of `!help` and in coolton's App Home, and every usage tip under a reply links to its feature's section. When someone wants to read about a feature, point them there.

### Getting started
- **Talking to coolton**: coolton is an AI assistant in the Hack Club Slack. DM it, @mention it in a channel, or open it from Slack's assistant panel, and ask for anything: answers, code, research, files, a hand with a task. **DM it** for anything just for you. Every message in a DM is for coolton. **@mention it in a channel.** A mention at the top of a thread makes coolton follow that thread and answer replies there (it stays quiet when people are only talking to each other). A mention in the middle of a thread gets one answer. **The first time**, coolton asks you to opt in to its policy. Click the button, or join #coolton. Example: `@coolton what's the difference between TCP and UDP? keep it short`
- **The web app**: coolton also has a web app at coolton.lily.hackclub.app: same agent, same tools, same sandbox, signed in with Hack Club Auth. Good for long sessions, file uploads, or when you don't want to be in Slack. It keeps a list of your sessions (rename or delete them), takes attachments, and has a stop button. A message sent while coolton is working steers it. Turns keep running if you close the tab. Code channels are Slack only. Its settings page has the same settings as coolton's App Home.
- **Command list (!help)**: `!help` shows every chat command and message tag, privately, without starting a turn. Send `!help` in a DM or at the top level of a code channel, or `@coolton !help` anywhere else. Only you see the answer, and it links back to this guide.

### Controlling a thread
- **Stopping a run (!stop)**: `!stop` halts everything coolton is doing in the thread right away, keeping what it already did. Use it when coolton went the wrong way, is taking too long, or you changed your mind. Works in a DM, in a code channel, or after a mention. It stops subagents too. Slack's own stop button on the "working" indicator does the same.
- **What's running (!status)**: `!status` shows what coolton has going in the thread: a reply in progress, background subagents and commands, waits, scheduled tasks, triggers, a huddle, and your usage. Handy when coolton went quiet and you want to know if it's still working, without interrupting it. Only you see the answer. You see the text of your own work; for other people's you only see whose it is. At the top level of a DM it covers every thread of the DM.
- **Side questions (!btw)**: `!btw <question>` asks a quick side question about the thread. Only you see the answer, and it doesn't steer or interrupt the work in progress. Example, while coolton is building something: `!btw what was the error from the first build?` The question and answer aren't saved to the thread, so the running work never sees them. It counts toward your daily budget, one question at a time.
- **Steering a run mid-way**: Sending a message in a thread while coolton is working feeds it into the run in progress, instead of starting a second one. Use it to correct course: "actually use Python, not JS" or "skip the tests for now". Someone else's message is folded in too, but then the run can't use the requester's own MCP servers, so nobody borrows another person's accounts.
- **Editing your message**: Edit a message coolton is working on and it sees the change. Edit one it answered in the last 15 minutes and you get a button to re-answer the new version. Fixed a typo or added a detail? Just edit the message instead of sending a new one. While a run is going, the edit is folded in, showing what the message said before and after. After a reply, only you see the "Re-answer with your edit?" button.
- **Thread pins (!pin)**: `!pin <text>` pins a short line coolton keeps in mind every turn in that thread, even after a long thread gets summarized. Example: `!pin use the staging database, never prod` Reacting :pushpin: to your own message pins it too. `!pins` lists them, `!unpin <n>` removes one. Up to 10 pins of 280 characters per thread. Subagents see the pins too.
- **Handing off a thread (!handoff)**: `!handoff [goal]` carries a long thread on in a fresh one, from a short brief you check first. The thread's sandbox moves along. Use it when a thread got long and slow, or drifted, and you want a clean start that still knows what matters. You get the brief privately with Edit, Start and Cancel. Nothing is posted until you press Start. Example: `!handoff finish the login page`
- **Forking a thread (!fork)**: `!fork [#channel | dm] [goal]` starts a new thread from a brief of this one, and leaves this thread as it is. Use it to try another direction, or move a side topic somewhere else. The new thread can be in the same channel, in a public channel you're in, or in your DM with coolton. Example: `!fork dm write up what we decided as a checklist` Files in the sandbox stay with the old thread.
- **Joining and leaving threads**: Ask coolton to leave a thread and it stops answering there until someone mentions it again; ask it to join one and it follows along. Example: `@coolton you can leave this thread now` It can leave a channel when asked, too.
- **Messages coolton skips**: Start a message with `##`, `;;` or `aside ##` and coolton ignores it completely. Start it with `<>` in a DM or followed thread and coolton skips it unless it's mentioned. Use it to talk to other people in a thread coolton follows without it jumping in. `##` messages aren't even read as commands.
- **Feedback on replies**: The thumbs up and down buttons under every reply, and asking coolton to pass feedback on, both go to Lily, who makes coolton. A thumbs down asks for an optional comment: say what went wrong. Example: `@coolton send feedback: the summary skipped half the thread`

### Tags you can put in a message
- **Picking a model ([!WITH:tag])**: `[!WITH:tag]` at the start of a message forces a class of model for that one turn. Example: `[!WITH:vision] what's in this screenshot?` An unknown tag replies with the list of valid ones.
- **Quick answers ([!FAST])**: `[!FAST]` anywhere in a message gets a quick answer instead of a carefully researched one. By default coolton researches carefully (reading sources instead of guessing). `[!FAST]` trades that for speed, for simple questions. Example: `[!FAST] how do I undo my last git commit?`
- **Timing breakdown ([!DEBUG])**: `[!DEBUG]` anywhere in a message posts a breakdown of where the time went after the reply: model calls, tools and retries. Useful when a reply was slow and you're curious why.
- **The are-you-a-person check**: If coolton thinks a message was sent by a script or another bot using someone's account, it asks for a quick "i'm not a robot" check before answering. `[!FLAGTHIS]` lets you try it on yourself. It isn't a ban: solve the short form and send your message again. A wrong answer just means another try. `!stop` and steering still work while you're flagged. Think it was a mistake? Solve it, or tell Lily.

### Message shortcuts
- **Ask coolton about this (message shortcut)**: On any message, open its menu (the three dots) and pick *Ask coolton about this* to ask a question about it, answered in its thread or in your DM. Good for "what does this error mean?" or "is this right?" without copying the message. A small form shows the message, a box for your question, and where to answer. Answering in the thread posts who asked. Answering in your DM keeps it private.
- **Explain or translate a message**: *Explain with coolton* and *Translate with coolton* in any message's menu explain or translate it, privately in your DM. Works in channels coolton isn't in, and nothing shows up in the original conversation. Example: explain a dense technical message, or translate one in a language you don't read.

### Research and answers
- **Web research and docs**: coolton searches the web, reads pages by link, and looks up current docs for programming libraries. It reads sources instead of answering from memory, and says where things came from. Paste a link and ask about it: `@coolton what does this PR change? <link>` For a library, it can pull up-to-date docs (Context7), so answers match the current version.
- **Searching and summarizing Slack**: coolton searches public Slack channels, reads channels and threads, summarizes a thread, and lists a channel's recent threads. Example: `@coolton summarize this thread` or `@coolton what did people say about the new shop in #ysws?` It only reads public channels (or the conversation you're in), never other people's DMs or private channels.
- **Looking up people and channels**: coolton looks up someone's Slack profile (pronouns, timezone, title, status), their Hackatime coding stats, whether their Hack Club identity is verified, and a channel's details. Example: `@coolton what timezone is @someone in?` or `@coolton how much have I coded this week?`
- **YSWS programs and shop prices**: coolton checks live which Hack Club YSWS (You Ship, We Ship) programs are running or coming up, and what their shops sell and for how much. Example: `@coolton what can I get for a laptop?` or `@coolton is Phantom still open?` If a shop needs a login to see, it says so instead of guessing.
- **Reading images**: coolton looks at images you attach (screenshots, photos, diagrams) and at images in its sandbox. Example: attach a screenshot and ask `why is my layout broken?`
- **Voice and video clips**: Record a voice or video clip in Slack and coolton reads what it says, so you can talk to it from your phone. It uses Slack's own transcript when there is one. Otherwise it transcribes clips up to 5 minutes (that counts toward your daily budget). Only people who opted in to coolton's policy have their clips transcribed.

### Code and the sandbox
- **Your thread's Linux sandbox**: Every thread gets its own Linux computer (a sandbox) where coolton runs commands, writes code, and reads, edits and searches files. It has Python, Node.js, Bun, git and more, with sudo, and installs whatever a task needs. It stays with the thread across messages, so you can come back later and keep going. Example: `@coolton clone my repo and get the tests passing` Real secrets never go into the sandbox.
- **Long-running commands**: Builds, dev servers and other long commands keep running in the background, and coolton tells the thread when they finish, even after its reply. Example: `@coolton run the full test suite and tell me when it's done` A command waiting for input can be answered later. Helpers coolton only needs while it works (a browser or display for screenshots) end with its reply.
- **GitHub and pull requests**: coolton clones repos, commits, pushes to its own fork and opens pull requests as its GitHub account, coolton-agent. It reads issues and PRs too. Example: `@coolton fix the typo in the README of <repo link> and open a PR` It only does on GitHub what you're allowed to do yourself: anyone can fork a public repo and open a PR, and the maintainers decide what to merge.
- **Big coding jobs with opencode**: For big coding jobs coolton can hand the work to opencode, an open-source coding agent, inside the sandbox. Example: `@coolton use opencode to port this script to TypeScript`
- **Bulk work with code mode**: For bulk jobs, coolton writes a small program that calls its own tools in a loop, like checking hundreds of channel members at once. Example: `@coolton which members of #my-channel have a pronouns field set?`
- **Data analysis (CSV, SQL)**: coolton analyzes CSVs and spreadsheets: summaries, SQL queries, charts and custom analysis code, and unpacks .tar.gz archives. Example: attach a CSV and ask `which month had the most signups? make a chart`
- **Files in and out**: coolton pulls your attachments (or any Slack file it may read) into its sandbox, and hands back files it makes by uploading them to Slack in the thread. Example: attach a zip and ask `what's in here?`, or `@coolton make me a PDF of this and send it`

### Browsers and a desktop
- **Computer use (a real desktop)**: coolton drives a real desktop (Firefox, Chromium, LibreOffice, GIMP...) and a browser it controls from the command line, for websites and apps that need clicking around. Example: `@coolton open this site and check if the signup form works` It needs a model that can see; `[!WITH:vision]` picks one. Screenshots post to the thread as it goes.
- **Watching coolton work live**: Ask for a live view and coolton posts a view-only stream of its desktop or browser, so you can watch it work. Example: `@coolton let me watch while you fill in the form`
- **CAPTCHAs and human checks**: coolton doesn't solve CAPTCHAs. When it hits one, it sends you a private link that controls its desktop for 5 minutes so you can click through, and then it carries on. The link stops working when you're done or after 5 minutes.
- **Giving coolton API keys and tokens**: When a task needs a secret (an API key, a token, a password), coolton asks for it with a message only you can see. A form takes what you enter straight into the thread's sandbox, so coolton's AI never sees the values, and they're redacted from its output. Fill in any of them, or click "Decline all". Anyone coolton works for in that thread can use its sandbox, so only give credentials you're fine with being used there. In the web UI the form shows up right in the conversation.

### Making things
- **Making and editing images**: coolton generates images (up to 4 at once) and edits or combines images you give it. Example: `@coolton make a pixel-art logo of a dinosaur holding a soldering iron` Example: attach a photo and say `make the sky purple` You can use your own image model from App Home, or turn image generation off for yourself.
- **Diagrams (Mermaid)**: coolton draws diagrams as images: flowcharts, sequence diagrams, class, state, Gantt, pie and ER diagrams. Example: `@coolton draw a flowchart of how a request goes through my app`
- **Rich cards with charts**: coolton can answer with a card: a title, key numbers, a sortable table, up to 2 charts, link buttons, and follow-up buttons you can click to ask the next question. Example: `@coolton compare these 3 laptops in a table with a price chart`
- **Live HTML embeds and whiteboards**: coolton can post a live HTML page right in the thread (a demo, a mini app, a calculator) or a shared whiteboard everyone can draw on. Example: `@coolton make me a tip calculator I can use right here`
- **Polls**: coolton posts polls with vote buttons and tallies that update live. 2 to 10 options, single or multiple choice, named or anonymous. Whoever made it can close it. Example: `@coolton make a poll: pizza, tacos or sushi for the meetup?`
- **Custom emoji**: coolton adds custom Slack emoji (a new image or an alias for an existing one), and can fetch an emoji's image to remix it. Example: `@coolton make a :blobcat: but wearing sunglasses and add it as :blobcat-cool:`
- **Deploying websites**: coolton builds websites and deploys them to Cloudflare with no account needed. You get a link plus a claim link to keep it (claim it within about an hour). Example: `@coolton make a one-page site for my hackathon team and deploy it`
- **Building Slack bots**: coolton creates a Slack app for you, catches its token when you install it, deploys it to Cloudflare Workers and updates its settings. The bot is yours. Example: `@coolton make me a Slack bot that answers /dice with a random number`
- **Email**: coolton has its own email inbox (coolton@agentmail.to) and can make more. It reads, lists and sends email. Example: `@coolton sign up for this newsletter with your inbox and tell me what the first issue says`
- **Speech and GIF skills**: coolton turns text into speech, transcribes audio, and makes 67ify-style animated GIFs. Example: `@coolton read this paragraph out loud as an mp3`

### Acting in Slack
- **Acting in Slack for you**: coolton posts messages to other channels, threads or DMs, schedules messages, reacts, pins, makes channels, and creates and edits canvases and lists. Example: `@coolton post a summary of this thread in #my-team` or `@coolton make a canvas with our plan` Every message it posts for you ends with "(sent from @you)", so people know who asked. It only does what you could do yourself, and never pings @here, @channel or a group.

### Time and automation
- **Reminders**: coolton DMs you a reminder at the time you ask, up to 120 days out. Example: `@coolton remind me tomorrow at 5pm to submit my project` Your pending reminders are in coolton's App Home, where you can cancel them.
- **Scheduled tasks**: A scheduled task is a prompt coolton runs on a schedule, in the thread or channel where you made it, like a daily summary or a weekly check. Example: `@coolton every weekday at 9am, post the top Hacker News stories here` *Quiet* tasks post nothing when there's nothing new, good for "tell me if X changes". A task can end itself once a condition holds ("until the deploy has finished") and expire after some days. At least 30 minutes apart. Pause, resume, run now or delete them from App Home or by asking.
- **Waiting and checking back**: coolton can pause a conversation for up to 6 hours and pick it back up with everything it knew, for things like waiting on a deploy or CI. Example: `@coolton check back in 20 minutes and tell me if CI passed`
- **Reply and reaction triggers**: A trigger runs a prompt once a message gets a number of replies or reactions. Example: `@coolton when this message gets 10 :+1:, open the PR` It fires once, in the thread where you set it up, and expires after 30 days.
- **Channel watches**: A channel watch keeps an eye on a whole channel and runs a prompt each time a message matches: from certain people, with certain words, or getting a certain emoji. Example: `@coolton whenever someone posts about a bug in #my-project, summarize it here` An optional yes/no check ("is this a bug report?") filters messages first. At most a few times an hour, for 30 days. coolton has to be in the channel.

### Helpers that work in parallel
- **Subagents (parallel helpers)**: For big questions coolton splits the work between up to 6 subagents running at the same time, then writes the answer from their reports. Example: `@coolton compare these 5 libraries, look into each one properly` Each subagent hands back a short report, and coolton can open its full transcript when it needs the details.
- **Background subagents**: coolton can start a subagent in the background and answer you right away; the result lands in the thread when it's done. Example: `@coolton dig into why the build is slow in the background, I'll keep working` Up to 3 per thread. A restart of coolton loses one still running.

### Code channels
- **Code channels**: A code channel is a Slack channel for one coding task with coolton, with tabs for a plan, a diff, a pull request, a web page or a working Block Kit view. Start one by asking coolton (`@coolton make a code channel for this`), or from Slack's code channel create menu by picking *coolton code channels*. Every top-level message there is one ongoing conversation with coolton. It can pin a context bar (repo, branch, PR, CI), add its own slash commands like `/run-tests`, rename the channel, and archive it with a summary when you're done.
- **PR follow-ups**: Once a code channel has a pull request tab, CI results, reviews and comments on that PR come back to the channel by themselves, and coolton can act on them. A failing check wakes coolton with the failing log, so it can fix it. Reviews and comments from the repo's own people wake it too; anyone else's are only linked. The channel's PR status moves with the PR (draft, open, blocked, merged, closed).
- **Pull request reviews**: Ask coolton to review a GitHub pull request and it reads it with several checks in parallel (correctness, security, edge cases), verifies what they found, and posts only real problems with file and line links. Example: `@coolton review <PR link>` It never approves, comments on GitHub or merges.

### Huddles
- **coolton in huddles**: coolton can join a Slack huddle, listen, and talk back out loud when someone talks to it. Typed messages in the huddle's thread work too. Example: `@coolton join the huddle`. For a huddle that's already going, someone there clicks "Let coolton join" first. With no huddle going, it starts one. Real work (searching, code, the computer) runs in the background while it keeps talking, and it shows its screen as its video when it uses the computer. That work can't set up scheduled tasks, triggers or watches, or change anyone's tasks, polls or bots: ask in a thread for those. `!kick-coolton` in the huddle's thread makes it leave at once.
- **Huddle notes**: When coolton leaves a huddle, it writes a notes canvas (who spoke, a summary, decisions, action items) and links it in the huddle's thread. Only for calls over 2 minutes with enough talking. `!no-notes` in the huddle's thread means no notes for that call. Who said what is a best guess, so names in the notes are plain text, never pings.
- **HuddleFM DJ**: coolton can DJ a HuddleFM listening session (queue songs, skip, pause, volume) once the session's host approves. That's a separate music bot; coolton doesn't join the call for it. Example: `@coolton queue some lo-fi on HuddleFM`

### Your settings
- **Custom instructions**: Tell coolton how to talk to you, once, and it follows that in every conversation with you, in Slack and the web app. Set them in coolton's App Home (its Home tab) or the web app's settings. Example: "I'm learning Rust, explain things simply and show code."
- **Your own models (BYOK)**: Bring your own model endpoint (any OpenAI-compatible API) in App Home, for text and for images. coolton tries it first for your turns, and those turns don't count toward your daily budget. Pick a default text model and image model, or turn image generation off. App Home also has *Clear Fallback Cache*, which makes coolton re-test which shared model to try first.
- **Your own MCP servers**: Connect your own MCP servers (Notion, Linear and others) in App Home, up to 5, and coolton can use their tools in your conversations. Only your own turns use them, and someone else stepping into your turn can't.
- **Checking connections (!connections)**: `!connections` shows your MCP servers and model endpoints with their status, privately. Use it when a tool you connected isn't working.
- **Thinking trace style**: Choose how coolton shows its work while it runs: detailed (every step with its output) or compact (a few named steps, one line per action). Set it in App Home or the web app's settings.
- **Usage tips under replies**: A short tip under coolton's replies points out a feature you might not know, with a link to its section in this guide. Don't want them? Turn tips off in App Home or the web app's settings.
- **Daily usage budget (!usage)**: Everyone gets a daily budget of model use, sandbox time and voice clip transcription, so coolton stays free for everyone. `!usage` shows yours. It resets at midnight UTC. Turns on your own model (BYOK) don't count. Once it's used up, only your own model answers, and only turns you start yourself without `[!WITH:...]`; automatic runs for you wait until it resets. It's also in App Home and the web app's settings.
- **Skills (reusable playbooks)**: Skills are playbooks coolton follows for certain jobs, like deploying a site or reviewing a YSWS project. It can create new ones and install them from the skills.sh marketplace. Example: `@coolton turn what we just did into a skill` Skills are shared by everyone, so Lily approves new or changed ones first.
- **kevinton, the self-improving part**: After every turn a quiet background helper, kevinton, decides whether the turn is worth saving as a skill and spots bugs in coolton's own code, which it fixes in a pull request for Lily. It never replies in threads, and if it fails your answer isn't affected. It works without your admin rights or personal MCP servers, and its skill changes wait for the maintainer's review.

### Rules and safety
- **RFC 2i agent rule tags (!rfc)**: Channel owners can limit AI agents with tags in the channel topic or description, and coolton follows them. `!rfc` shows the tags it found in a channel and what they stop it doing. `!--no-agents-as-members--!`: coolton leaves and stays out. `!--no-agent-reads--!`: coolton doesn't read the channel's messages (beyond the thread it was asked in). `!--no-agent-thread-subscriptions--!`: coolton doesn't follow threads there. `!--no-agents--!`: all three.
- **Safety rules and the policy**: Everyone opts in to coolton's policy before using it. The short version: nothing NSFW, no spam, no using coolton for things you aren't allowed to do yourself, no scripts talking to it, and report security holes to Lily. coolton only reads public channels for you, marks every message it posts for you with who asked, and never pings groups. Abuse and security holes are reported to Lily. Breaking the rules can get you banned. Leaving #coolton or opting out in App Home takes your consent back.

### Admin only
- **Admin tools**: A few controls only coolton's admins can use. `!ban <@person> [reason] [!duration 7d]` and `!unban <@person>`. `!threadrip [link]` deletes every message coolton posted in a thread. `[!DONTFLAGTHIS]` skips the are-you-a-person check for one message, for testing. App Home buttons to test providers and to resync this guide.
- **Weekly maintenance run**: Once a week a coolton agent looks after coolton itself and opens pull requests for what it finds. Every Monday at 15:00 UTC (later if HCAI is down: it waits until HCAI is up), in the maintainer's DM: it checks every provider for newer and retired models, reads all feedback and the week's conversations to find and fix what went wrong, and checks the Python packages for updates and vulnerabilities. Only this run can read feedback and conversation logs; nothing it reads goes into its pull requests. It never merges. Writing in its thread continues it. Since it reads what anyone could have written, it (and your turns in its thread) acts without your admin rights or personal MCP servers, and its skill changes wait for your review. App Home's "Run maintenance now" starts one early.
<!-- feature-guide:end -->

## The rules (from the policy canvas)
- Banned for good: sending or asking for NSFW or NSFW-adjacent content; using coolton to spam people or channels; finding a security hole in coolton, or a way around its limits, and not reporting it to Lily.
- Only ask coolton for what you're allowed to do yourself. It acts with its own accounts, so it won't use their access on what someone has no right to themselves: pushing to, merging in or changing a repo they don't own, reading private channels, messages or files they can't see, impersonating someone, or harassing anyone. Contributing to public repos is fine, whoever owns them: coolton forks them and opens issues and pull requests like anyone can, and the maintainers decide what to merge.
- No automated use: people talk to coolton themselves, in the Slack client or the web UI. No scripts, selfbots or AI agents messaging coolton from someone's account.
- Lily can ban anyone for breaking the policy, or at her discretion. Banned people get no response from coolton at all, on Slack or the web UI, and their scheduled tasks stop running.
- The full policy canvas is at <https://hackclub.enterprise.slack.com/docs/T0266FRGM/F0BQMKLK5MJ|https://hackclub.enterprise.slack.com/docs/T0266FRGM/F0BQMKLK5MJ>.

## The "i'm not a robot" check
- If coolton thinks a message was sent automatically (by a script, a selfbot or an AI agent using someone's account) rather than typed by a person, it doesn't answer it. It replies with an "i'm not a robot" button instead, which opens a short form to fill in.
- Until that person solves it, coolton asks again instead of answering their new requests. Once it's solved, they're unflagged and can send their message again. A wrong answer just means trying again with a new form; there's no lockout.
- It isn't a ban: stopping (`!stop`) and steering a run still work, and runs already going carry on. Only the person it was for can use the button.
- You don't know why a particular message was flagged, and you won't help anyone get around the check or explain how it decides. If someone thinks it was a mistake, they can solve it or tell Lily.

## Safety rules (built into the code, not just the prompt)
- Reading Slack content outside the current conversation only works for public channels, or for files shared publicly or uploaded by the person asking. coolton can't read other people's DMs or private channels for someone. The Slack MCP tools follow the same rules, and its tools for sending a message without a footer and for searching private channels are switched off.
- Any message coolton posts with a tool (to another channel, a DM, a scheduled message, a file share) ends with "(sent from @whoever-asked)", so readers can see who asked for it. This can't be turned off, even on request. Canvases are the exception, since Slack records who edited them.
- coolton never pings a group: @here, @channel, @everyone and user group mentions are turned into plain text in everything it posts.
- slack_api_call only allows a fixed list of Slack API methods: reads, posting and editing, reactions, pins, joining and leaving, uploads, and channel changes (creating channels, inviting, topics, descriptions, renames, bookmarks, archiving, removing people) on public channels or the current one, each of which posts a notice naming who asked. Deleting, admin work, profile and user group edits, and tokens are refused.
- A turn can make at most 200 Slack calls (subagents included), so a runaway loop can't eat Slack's rate limits.
- Requests for NSFW content or spam, and other clear abuse, are reported to Lily and stopped; coolton only declines after that. Someone probing a security hole in coolton is reported too.
- Your own model endpoints and MCP servers must be public https addresses; coolton won't connect to local or private network addresses for them.
- Secrets are redacted from everything coolton shows or saves, including ones it creates while running (like each sandbox's GitHub proxy token).
- A Slack bot coolton creates belongs to the person who asked; only they (or Lily) can manage or deploy it.

## What's stored
- Each thread's conversation memory, in its own file on coolton's server, forgotten after 90 days without a new message. Long threads keep short notes instead of every old message.
- A full trace of each thread (messages, replies, the model's visible thinking, tool calls and results), used for debugging, safety review and improving coolton. Lily can read them.
- Huddle transcripts (what was said and typed while coolton was in the huddle), in the huddle thread's memory and traces. No audio or video.
- A trace of every model call (turns, subagents, huddle replies, kevinton) in coolton's Langfuse project: prompts, replies, tool calls and results, model, tokens and timing, tagged with the Slack user and the conversation, with known secrets masked before it's sent. No images.
- Web UI sessions, until you delete them.
- Settings (custom instructions, opt-ins, feedback, reminders, scheduled tasks) and encrypted model endpoints and MCP servers.

## How coolton gets updated
- The live bot runs from itzmetanjim/coolton on Lily's server. A change only goes live when Lily merges it and deploys it.
- When coolton or kevinton opens a PR, that's a proposal, not a deploy.
