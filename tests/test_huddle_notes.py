"""Notes from a huddle (agent.huddle.notes): when coolton leaves a call, a canvas written
from its transcript and one message linking to it, only in the huddle's own thread, and
never after a kick, a !no-notes, or a short call. Runs without aiortc (agent.huddle.session
isn't imported)."""
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from agent import huddle, rfc_tags, usage_budget
from agent.created_slack_files import created_for
from agent.huddle import notes

HEADER = "[Transcript of the Slack huddle (a voice call) you joined from this thread on 2026-12-14 at 10:00:00 UTC."
NAMES = {"U1": "Lily", "U2": "Sam", "U3": "Ada"}
LINES = [
    "10:00 coolton joined the huddle",
    "10:00 [voice] Lily: okay so the demo is on friday",
    "10:01 [voice] Sam: I can do the slides",
    "10:01 coolton said: Sounds good.",
    "10:02 [chat] Ada: <@UBOT> remind <@U2> about the logo <!channel>",
    "10:03 [voice] someone: what about the venue",
    "10:04 [voice] Lily: still not booked",
    "10:05 [voice] Sam: I'll ask the school tomorrow",
    "10:06 [task 1 finished] found three venues\nLily's home address is 1 Elm St",
    "10:07 coolton left the huddle: everyone else left",
]
ANSWER = """SUMMARY: Planning Friday's demo <@U1> and who does what.
## Summary
- The demo is on Friday.
## Decisions
- Sam makes the slides.
## Action items
- <@U2>: make the slides ![](@U2)
- Sam: ask the school about the venue
## Open questions
- Where is the venue? <!here>"""


@pytest.fixture
def slack(monkeypatch, tmp_path):
    """The bot client, cooltonUser's client (canvases are its own, like the Slack MCP's),
    canvas sharing, the summarizer and the thread's stored history, all stubbed."""
    from thread_context.store import ConversationStore

    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-coolton-user")
    monkeypatch.setenv("COOLTON_BOT_ID", "UBOT")
    store = ConversationStore(directory=str(tmp_path), legacy_file=None)
    monkeypatch.setattr("thread_context.conversation_store", store)
    store.set_history("C1", "9.9", [
        ModelRequest(parts=[UserPromptPart(content="join the huddle")]),
        ModelResponse(parts=[TextPart(content="joining!")]),
        ModelRequest(parts=[UserPromptPart(content=HEADER + " It's your memory of the call.]\n10:00 hi")]),
    ], last_seen_ts="9.9")

    state = SimpleNamespace(canvases=[], shared=[], asked=[], store=store, files_info=[], deleted=[])

    class UserClient:
        def __init__(self, token):
            assert token == "xoxp-coolton-user"

        def canvases_create(self, **kwargs):
            state.canvases.append(kwargs)
            return {"ok": True, "canvas_id": "F0NOTES1"}

        def canvases_delete(self, canvas_id):
            state.deleted.append(canvas_id)

        def files_info(self, file):
            state.files_info.append(file)
            return {"ok": True, "file": {"permalink": "https://x.slack.com/docs/T1/F0NOTES1"}}

    monkeypatch.setattr("slack_sdk.WebClient", UserClient)
    monkeypatch.setattr("agent.canvas_sharing.share_new_canvas",
                        lambda canvas_id, channel_id, requester_id, private=False:
                        state.shared.append((canvas_id, channel_id, requester_id, private)) or [])

    def ask(task, deps):
        state.asked.append((task, deps))
        return ANSWER

    monkeypatch.setattr(notes, "_ask", ask)
    state.bot = Mock()
    return state


def _post(state, requester="U1", lines=LINES):
    return notes.post_notes(state.bot, "C1", "9.9", requester, lines, time.time() - 600, NAMES, HEADER)


def test_notes_become_a_canvas_linked_once_in_the_huddle_thread(slack):
    assert _post(slack) == "F0NOTES1"

    assert len(slack.canvases) == 1
    markdown = slack.canvases[0]["document_content"]["markdown"]
    assert "**Who spoke or typed:** Lily, Sam, Ada\n" in markdown  # "someone" isn't a person
    assert "- Sam: make the slides" in markdown and "- Sam: ask the school about the venue" in markdown
    # Who said what is a guess: names in plain text, nothing that pings anyone.
    for ping in ("<@", "![](@", "<!here>", "<!channel>"):
        assert ping not in markdown

    posts = slack.bot.chat_postMessage.call_args_list
    assert len(posts) == 1
    post = posts[0].kwargs
    assert (post["channel"], post["thread_ts"]) == ("C1", "9.9")
    assert post["text"] == ("notes from the huddle: Planning Friday's demo Lily and who does what. "
                            "<https://x.slack.com/docs/T1/F0NOTES1|open the notes canvas>")

    # Shared only with the huddle's channel, never the channels other canvases go to.
    assert slack.shared == [("F0NOTES1", "C1", "U1", True)]
    assert created_for("F0NOTES1", "C1", "")

    # The summarizer is charged to whoever asked coolton in, and never sees raw mentions.
    task, deps = slack.asked[0]
    # Everyone's words: never the requester's own (BYOK) endpoint, but their budget.
    assert (deps.user_id, deps.on_behalf_of, deps.channel_id, deps.thread_ts) == ("AUTOMATED", "U1", "C1", "9.9")
    transcript = task.split("Transcript:\n", 1)[1]
    assert "[chat] Ada: coolton remind Sam about the logo @channel" in transcript and "<@" not in transcript
    # Only what was said and typed: what subagents found never went to the call, and the
    # canvas is open to the whole channel.
    assert "[voice] Sam: I'll ask the school tomorrow" in transcript
    assert "three venues" not in transcript and "Elm St" not in transcript

    # A later turn in the thread can find the canvas from the call's saved transcript.
    history = slack.store.get_history("C1", "9.9")
    assert len(history) == 3
    assert history[-1].parts[0].content.endswith("10:00 hi\n[huddle notes canvas: F0NOTES1]")
    assert history[0].parts[0].content == "join the huddle"


def test_no_notes_in_a_channel_tagged_no_agents_as_members(slack, monkeypatch):
    left = []
    monkeypatch.setattr(rfc_tags, "leave", left.append)
    rfc_tags.TEST_CHANNELS["C1"] = {"topic": {"value": "!--no-agents-as-members--!"}}

    assert _post(slack) is None
    assert left == ["C1"] and slack.asked == [] and slack.canvases == []
    assert not slack.bot.chat_postMessage.called


def test_no_notes_when_the_requester_is_over_budget(slack, monkeypatch):
    monkeypatch.setattr(usage_budget, "token_budget", lambda: 1000)
    usage_budget._add("U1", tokens=1000)

    assert _post(slack) is None
    assert slack.asked == [] and slack.canvases == [] and not slack.bot.chat_postMessage.called


def test_a_failing_summarizer_posts_nothing_and_doesnt_raise(slack, monkeypatch):
    def broken(task, deps):
        raise RuntimeError("every provider failed")

    monkeypatch.setattr(notes, "_ask", broken)
    assert _post(slack) is None
    assert slack.canvases == [] and not slack.bot.chat_postMessage.called


def _start(monkeypatch, *, kicked=False, notes_off=False, minutes=10.0, lines=LINES):
    started = []
    monkeypatch.setattr(notes, "post_notes", lambda *args: started.append(args))
    thread = notes.start(Mock(), channel_id="C1", thread_ts="9.9", requester_id="U1", lines=lines,
                         joined_at=time.time() - minutes * 60, names=NAMES, record_header=HEADER,
                         kicked=kicked, notes_off=notes_off)
    if thread is not None:
        thread.join(5)
    return started


def test_which_calls_get_notes(monkeypatch):
    started = _start(monkeypatch)
    assert len(started) == 1 and started[0][1:4] == ("C1", "9.9", "U1")

    assert _start(monkeypatch, kicked=True) == []
    assert _start(monkeypatch, notes_off=True) == []
    assert _start(monkeypatch, minutes=1.5) == []  # too short
    # Long enough, but hardly anyone said anything (coolton's own lines don't count).
    quiet = [line for line in LINES if "[voice]" not in line]
    assert notes.spoken_lines(quiet) == 1 and _start(monkeypatch, lines=quiet) == []


class _Session:
    def __init__(self):
        self.notes_off = False
        self.stops = []
        self.loop = None

    def stop(self, reason, kicked=False):
        self.stops.append((reason, kicked))


@pytest.fixture
def in_huddle(monkeypatch):
    session = _Session()
    monkeypatch.setitem(huddle._sessions, ("C1", "9.9"), session)
    monkeypatch.setattr(huddle.asyncio, "run_coroutine_threadsafe", lambda result, loop: None)
    return session


def test_no_notes_in_the_thread_turns_notes_off_without_leaving(in_huddle):
    client = Mock()
    assert huddle.kick(client, "C1", "9.9", "U2", "!no-notes")
    assert in_huddle.notes_off and in_huddle.stops == []
    post = client.chat_postMessage.call_args.kwargs
    assert (post["channel"], post["thread_ts"]) == ("C1", "9.9") and "won't post notes" in post["text"]

    # Only in the thread of a huddle coolton is in, and only as the whole message.
    assert not huddle.kick(Mock(), "C1", "1.1", "U2", "!no-notes")
    assert not huddle.no_notes(Mock(), "C1", "9.9", "U2", "please no !no-notes")


def test_a_kick_stops_the_session_as_kicked(in_huddle):
    assert huddle.kick(Mock(), "C1", "9.9", "U3", "!kick-coolton")
    assert in_huddle.stops == [("<@U3> kicked it", True)]


def test_a_no_notes_or_kick_just_after_coolton_left_calls_off_the_notes_being_written(slack, monkeypatch):
    thread_client = Mock()

    def ask(task, deps):  # someone types !no-notes while the summarizer is still writing
        assert huddle.kick(thread_client, "C1", "9.9", "U2", "!no-notes")
        return ANSWER

    monkeypatch.setattr(notes, "_ask", ask)
    notes.start(slack.bot, channel_id="C1", thread_ts="9.9", requester_id="U1", lines=LINES,
                joined_at=time.time() - 600, names=NAMES, record_header=HEADER, kicked=False,
                notes_off=False).join(5)
    assert slack.canvases == [] and not slack.bot.chat_postMessage.called
    post = thread_client.chat_postMessage.call_args.kwargs
    assert (post["channel"], post["thread_ts"]) == ("C1", "9.9") and "won't post notes" in post["text"]
    # Nothing is being written any more, so neither command is coolton's now.
    assert not huddle.kick(Mock(), "C1", "9.9", "U2", "!no-notes")
    assert not huddle.kick(Mock(), "C1", "9.9", "U2", "!kick-coolton")

    # A kick that lands once the canvas exists takes the canvas back instead of linking it.
    monkeypatch.setattr(notes, "_ask", lambda task, deps: ANSWER)
    monkeypatch.setattr("agent.canvas_sharing.share_new_canvas",
                        lambda *args, **kwargs: huddle.kick(Mock(), "C1", "9.9", "U3", "!kick-coolton") and [])
    notes.start(slack.bot, channel_id="C1", thread_ts="9.9", requester_id="U1", lines=LINES,
                joined_at=time.time() - 600, names=NAMES, record_header=HEADER, kicked=False,
                notes_off=False).join(5)
    assert len(slack.canvases) == 1 and slack.deleted == ["F0NOTES1"]
    assert not slack.bot.chat_postMessage.called


def test_an_answer_wrapped_in_a_code_block_still_splits():
    answer = "```markdown\nSUMMARY: Demo planning.\n## Summary\n- Friday\n```"
    assert notes._split(answer) == ("Demo planning.", "## Summary\n- Friday")
