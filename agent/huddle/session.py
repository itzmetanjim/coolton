"""One huddle coolton is in: hearing it, deciding when to talk, talking, and showing its
desktop.

The pieces (agent.huddle.chime, .speech, .media, .voice_agent) are wired together here,
for low latency the way voice agents usually are:
- Streaming all the way: the call's audio streams into Flux, the reply streams out of the
  model, and each sentence goes to text-to-speech as soon as it's written, so coolton
  starts talking while the rest of the reply is still being made.
- Turn detection is Flux's: on EagerEndOfTurn a reply starts speculatively, and is only
  heard (or allowed to delegate or post) once EndOfTurn confirms the turn really ended
  with the same words; TurnResumed drops it.
- Barge-in: when someone starts talking over coolton it pauses at once. A real
  interruption (a few words, or the end of a turn that isn't just "mm-hmm") stops the
  reply for good; a backchannel lets it carry on. The history keeps only what was heard.
- Delegated work runs in the background (voice_agent's tools), so coolton acknowledges at
  once and announces the result when it lands, without making anyone wait in silence.

A huddle is a group call, so not everything said is for coolton. It answers a turn that
names it, any turn when it's alone with one person, and follow-ups right after it spoke
(where the model may still pick <silent/>); everything else is kept as context.

What happened in the call (what people said and typed, what coolton got to say before
anyone cut in, its tasks) is kept as a transcript, saved as one message in the huddle
thread's stored history (thread_context), so coolton remembers the call when it's
mentioned there later. It's saved every half minute while the call goes on, so a restart
mid-call loses little, and each save replaces the last. When coolton leaves, the
transcript also becomes a notes canvas in the thread (agent.huddle.notes).
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import (
    ModelRequest, ModelResponse, PartDeltaEvent, PartEndEvent, PartStartEvent, TextPart, TextPartDelta,
    UserPromptPart,
)

from agent.huddle.chime import Attendees, ChimeConnection
from agent.huddle.media import DesktopCapture, DesktopTrack, MicResampler, SpeakerTrack
from agent.huddle.slack_api import JoinedHuddle
from agent.huddle.voice_agent import ReplyParser, VoiceDeps, voice_agent

logger = logging.getLogger(__name__)

FOLLOW_UP_SECONDS = 20.0
ALONE_SECONDS = 60.0
VIDEO_LINGER_SECONDS = 30.0
_BACKCHANNEL_WORDS = 2
_INTERRUPT_WORDS = 3
_HEARD_LINES = 30
_HISTORY_MESSAGES = 80
_RESULT_CHARS = 12_000
_TRANSCRIPT_SAVE_SECONDS = 30.0
_TRANSCRIPT_CHARS = 60_000
_NAME = re.compile(r"\b(?:cool\s?ton|coulton|colton|kolton|culton|coltan|coolten)\b", re.IGNORECASE)
_MODEL_SETTINGS = {
    "openai_reasoning_effort": "low",
    "max_tokens": 1000,
    "openai_prompt_cache_key": "coolton-huddle",
    "anthropic_cache_instructions": True,
}
_TASK_NOTE = (
    "\n\n(This task comes from coolton in a live Slack huddle. Reply with what coolton should "
    "tell people: the answer first, then links and details. If you use the desktop "
    "(computer_use, or agent-browser with --headed), call computer_stream_tool or "
    "agent_browser_stream_tool first: in a huddle that shows your screen as coolton's video.)"
)
# What a huddle task never gets: tools that act on what someone already owns (their
# scheduled tasks, polls, triggers and watches, Slack bots), found by whose task it is,
# or that leave a standing job in their name (a scheduled task runs later as its owner,
# a trigger or watch on their behalf, each with their rights). Anyone in the call can
# ask, and who spoke is a guess, so it isn't anyone's to manage or act as.
HUDDLE_EXCLUDED_TOOLS = frozenset({
    "create_scheduled_task_tool", "create_trigger_tool", "create_channel_watch_tool",
    "list_scheduled_tasks_tool", "pause_scheduled_task_tool", "resume_scheduled_task_tool",
    "delete_scheduled_task_tool", "close_poll_tool", "list_triggers_tool", "cancel_trigger_tool",
    "check_bot_install_status_tool", "register_bot_tokens_tool", "wrangler_bot_deploy_tool",
    "update_slack_bot_manifest_tool",
})
_GREETING = "Hi, coolton here."
# Longer than Voice.flush can wait for Deepgram's flush limit.
_TTS_STALL_SECONDS = 75.0
# A huddle coolton started that nobody joins: leave after this long.
NOBODY_CAME_SECONDS = 180.0


def _words(text: str) -> int:
    return len(text.split())


def _same_words(a: str, b: str) -> bool:
    def norm(text: str) -> list[str]:
        return re.sub(r"[^\w\s']", "", text.lower()).split()
    return norm(a) == norm(b)


def _text_delta(event) -> str:
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
        return event.part.content
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
        return event.delta.content_delta
    return ""


def voice_models() -> list:
    """The models a huddle reply tries, in coolton's own fallback order: its default chat
    model first (agent.agent._resolve_provider_order). Never anyone's own endpoint (BYOK):
    everything said in the call would go to a server the person who invited coolton picked."""
    from agent.agent import _resolve_provider_order, chain_model

    return [(name, chain_model(config)) for name, config in _resolve_provider_order(None)[:3]]


class _Reply:
    def __init__(self, prompt: str, user_id: str | None, confirmed: bool, fixed_text: str | None = None):
        self.prompt = prompt
        self.user_id = user_id
        self.confirmed = asyncio.Event()
        if confirmed:
            self.confirmed.set()
        self.fixed_text = fixed_text  # say this instead of asking the model
        self.source = ""  # the transcript a speculative reply was started on
        self.consumed = 0  # context lines this reply's prompt took from session._heard
        self.task: asyncio.Task | None = None
        # [sentence, where its audio starts in SpeakerTrack.enqueued once it arrives]
        self.sentences: list[list] = []
        self.audio_index = 0
        self.acted = False
        self.leave = False
        self.heard: str | None = None
        self.settled = False  # an interruption was accounted for (HuddleSession._settle_interrupted)

    @property
    def unflushed(self) -> int:
        return len(self.sentences) - self.audio_index

    def heard_text(self, played: int) -> str:
        return " ".join(text for text, start in self.sentences if start is not None and start < played)


class HuddleSession:
    def __init__(self, joined: JoinedHuddle, *, client, requester_id: str, request_text: str, on_closed=None,
                 started: bool = False):
        # coolton started this huddle (nobody was in a call to approve it) rather than joining one.
        self.started = started
        self.joined = joined
        self.channel_id = joined.channel_id
        self.thread_ts = joined.thread_ts
        self.client = client
        self.requester_id = requester_id
        self.request_text = request_text
        self._on_closed = on_closed
        self.speaker = SpeakerTrack()
        self.attendees = Attendees(joined.attendee.get("AttendeeId", ""))
        self.chime = None
        self.listener = None
        self.voice = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.models: list = []
        self.history: list = []
        self._intro = ""
        self._heard: list[str] = []
        self._reply: _Reply | None = None
        self._speculative: _Reply | None = None
        self._barge = False
        self._user_talking = False
        self._last_spoke = 0.0
        self._queue: asyncio.Queue = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="huddle-task")
        self._task_seq = 0
        self._delegations = 0
        self._capture: DesktopCapture | None = None
        self._desktop_seen = 0.0
        self._alone_since: float | None = None
        self._seen_others = False
        self._names: dict[str, str] = {}
        self._looking_up: set[str] = set()
        self._stopping = False
        self._quiet = False
        self._transcript: list[str] = []
        self._transcript_saved = 0
        self._last_save = 0.0
        self._joined_at: float | None = None
        # Someone typed !no-notes in the thread (or coolton is restarting): no notes canvas
        # when it leaves (agent.huddle.notes).
        self.notes_off = False

    # -- lifecycle ---------------------------------------------------------------------

    async def start(self) -> None:
        from agent.huddle.speech import Listener, Voice

        self.loop = asyncio.get_running_loop()
        api_key = os.environ["DEEPGRAM_API_KEY"]
        if not self.models:
            self.models = await self.loop.run_in_executor(None, voice_models)
        self.voice = Voice(api_key, self._on_tts_audio, self._on_tts_flushed)
        self.listener = Listener(api_key, self.on_turn)
        mic = MicResampler()
        self.chime = ChimeConnection(
            self.joined.meeting, self.joined.attendee, speaker=self.speaker,
            on_mic_frame=lambda frame: self.listener.feed(mic(frame)),
            on_signal_frame=self._on_signal,
            on_ended=lambda reason: asyncio.ensure_future(self.stop(reason)),
        )
        await self.chime.start()
        self._tasks = [asyncio.create_task(c) for c in (self.listener.run(), self._work(), self._housekeeping())]
        for user_id in [self.requester_id, *self.joined.participant_ids]:
            self._learn_name(user_id)
        requester = await self._name(self.requester_id)
        self._intro = (f"[huddle] You just {'started' if self.started else 'joined'} this huddle because {requester} asked you to "
                       f"(their message: {self.request_text!r}).")
        from agent.policy_consent import POLICY_URL

        await self._post(
            f"{'started' if self.started else 'joined'} the huddle :wave: while I'm here, what's said in the "
            "call is transcribed (by Deepgram) so I can answer, and everyone in it is covered by the "
            f"<{POLICY_URL}|coolton policy>. Say \"coolton\" to talk to me, or type in this thread. "
            "When I leave, I post notes from the call here (type `!no-notes` to skip them). "
            "Type `!kick-coolton` here to make me leave."
        )
        self._joined_at = time.time()
        self._last_save = time.monotonic()
        self._log("coolton joined the huddle")
        self._speak(_GREETING)

    async def stop(self, reason: str, *, kicked: bool = False, quiet: bool = False) -> None:
        """Leave the huddle. `kicked`: someone typed !kick-coolton, so no notes either.
        `quiet`: coolton may no longer act in the channel (RFC 2i), so it posts nothing there,
        notes included."""
        if self._stopping:
            return
        self._stopping = True
        self._quiet = quiet
        logger.info("Leaving huddle %s/%s: %s", self.channel_id, self.thread_ts, reason)
        for task in self._tasks:
            task.cancel()
        for reply in (self._reply, self._speculative):
            if reply is not None and reply.task is not None:
                reply.task.cancel()
        if self._capture is not None:
            self._capture.stop()
            self._capture = None
        for closing in (self.chime and self.chime.leave(), self.voice and self.voice.close()):
            if closing is not None:
                try:
                    await closing
                except Exception as e:
                    logger.warning("Error while leaving the huddle: %s", e)
        if not quiet:
            await self._post(f"left the huddle: {reason}.")
        self._log(f"coolton left the huddle: {reason}")
        await self._save_transcript()
        self._executor.shutdown(wait=False)
        try:
            from agent.huddle import notes

            notes.start(
                self.client, channel_id=self.channel_id, thread_ts=self.thread_ts, requester_id=self.requester_id,
                lines=list(self._transcript), joined_at=self._joined_at, names=dict(self._names),
                record_header=self._record_header, kicked=kicked or quiet, notes_off=self.notes_off,
            )
        except Exception:
            logger.exception("Couldn't start the huddle notes")
        if self._on_closed:
            self._on_closed(self)

    @property
    def video_on(self) -> bool:
        return self._capture is not None

    # -- hearing -----------------------------------------------------------------------

    async def on_turn(self, info) -> None:
        """One of Flux's TurnInfo events (agent.huddle.speech.Listener)."""
        event = str(getattr(info, "event", ""))
        text = (getattr(info, "transcript", "") or "").strip()
        if event == "StartOfTurn":
            self._user_talking = True
            if self.speaker.busy or (self._reply is not None and self._reply.unflushed):
                self.speaker.pause()
                self._barge = True
        elif event == "Update":
            if self._barge and _words(text) >= _INTERRUPT_WORDS:
                await self._interrupt()
        elif event == "EagerEndOfTurn":
            if text and self._speculative is None and self._addressed(text):
                line, user_id = self._voice_line(text, info)
                reply = self._start_reply([line], user_id, confirmed=False)
                reply.source = text
        elif event == "TurnResumed":
            self._drop_speculative()
        elif event == "EndOfTurn":
            self._user_talking = False
            await self._end_turn(text, info)

    async def _end_turn(self, text: str, info) -> None:
        if self._barge:
            if not text or (_words(text) <= _BACKCHANNEL_WORDS and not _NAME.search(text)):
                # "mm-hmm": carry on talking.
                self._barge = False
                self.speaker.resume()
                self._drop_speculative()
                if text:
                    line = self._voice_line(text, info)[0]
                    self._log(line)
                    self._remember(line)
                return
            changed = await self._interrupt()
        else:
            changed = False
        speculative, self._speculative = self._speculative, None
        if not text:
            if speculative is not None:
                speculative.task.cancel()
            return
        line, user_id = self._voice_line(text, info)
        self._log(line)
        if not self._addressed(text) or not await self._may_answer(user_id):
            if speculative is not None:
                speculative.task.cancel()
            self._remember(line)
            return
        if self._reply is not None:
            changed = await self._interrupt() or changed
        # A speculative reply started before the interrupted one was accounted for (what
        # it said, or its unanswered prompt) wouldn't know about it: start over instead.
        if speculative is not None and not changed and _same_words(speculative.source, text):
            self._confirm(speculative)
            return
        if speculative is not None:
            speculative.task.cancel()
        self._start_reply([line], user_id, confirmed=True)

    def on_chat(self, user_id: str, text: str) -> None:
        """A message in the huddle's thread (agent.huddle.route_chat)."""
        asyncio.ensure_future(self._chat(user_id, text))

    async def _chat(self, user_id: str, text: str) -> None:
        bot_id = os.environ.get("COOLTON_BOT_ID", "")
        named = bool(bot_id and f"<@{bot_id}>" in text) or bool(_NAME.search(text))
        name = await self._name(user_id)
        # As posted, so a later turn in the thread knows it already saw this message
        # (thread_context.thread_history.build_unseen_messages).
        self._log(f"[chat] {name}: {text}")
        if bot_id:
            text = text.replace(f"<@{bot_id}>", "@coolton")
        line = f"[chat] {name}: {text}"
        if (named or self._addressed(text)) and await self._may_answer(user_id):
            self._queue.put_nowait((line, user_id))
        else:
            self._remember(line)

    def _addressed(self, text: str) -> bool:
        return (
            bool(_NAME.search(text))
            or len(self.attendees.others) <= 1
            or time.monotonic() - self._last_spoke < FOLLOW_UP_SECONDS
        )

    def _voice_line(self, text: str, info) -> tuple[str, str | None]:
        """The transcript line for a turn, with whoever was loudest while it was said."""
        user_id = None
        epoch = self.listener.epoch if self.listener is not None else None
        if epoch is not None:
            start = epoch + float(getattr(info, "audio_window_start", 0) or 0)
            end = epoch + float(getattr(info, "audio_window_end", 0) or 0)
            user_id = self.attendees.user_id(self.attendees.loudest(start, end))
        name = self._names.get(user_id or "", "someone")
        return f"[voice] {name}: {text}", user_id

    def _remember(self, line: str) -> None:
        self._heard.append(line)
        dropped = len(self._heard) - _HEARD_LINES
        if dropped > 0:
            del self._heard[:dropped]
            if self._speculative is not None:
                self._speculative.consumed = max(0, self._speculative.consumed - dropped)

    async def _may_answer(self, user_id: str | None) -> bool:
        """Everyone in the huddle gets answers, except banned people: the huddle opted in to
        coolton's policy as a whole when someone approved it joining (agent.huddle.request_join)."""
        from agent.ban_store import is_banned

        return not (user_id and is_banned(user_id))

    # -- replying ----------------------------------------------------------------------

    def _start_reply(self, lines: list[str], user_id: str | None, *, confirmed: bool) -> _Reply:
        context = ([self._intro] if self._intro else []) + self._heard
        reply = _Reply("\n".join(context + lines), user_id, confirmed)
        reply.consumed = len(self._heard)
        if confirmed:
            self._take_context(reply)
            self._reply = reply
        else:
            self._speculative = reply
        reply.task = asyncio.create_task(self._run_reply(reply))
        return reply

    def _speak(self, text: str) -> None:
        """Say a fixed line, not part of the conversation."""
        reply = _Reply("", None, confirmed=True, fixed_text=text)
        self._reply = reply
        reply.task = asyncio.create_task(self._run_reply(reply))

    def _take_context(self, reply: _Reply) -> None:
        self._intro = ""
        del self._heard[:reply.consumed]

    def _confirm(self, reply: _Reply) -> None:
        self._take_context(reply)
        self._reply = reply
        reply.confirmed.set()

    def _drop_speculative(self) -> None:
        speculative, self._speculative = self._speculative, None
        if speculative is not None:
            speculative.task.cancel()

    async def _interrupt(self) -> bool:
        """Stop the reply being said. Returns whether that changed the history or context
        (see _settle_interrupted)."""
        self._barge = False
        reply, self._reply = self._reply, None
        changed = False
        if reply is not None:
            reply.heard = reply.heard_text(self.speaker.played)
            changed = self._settle_interrupted(reply)
            reply.task.cancel()
        self.speaker.clear()
        self.speaker.resume()
        await self.voice.clear()
        return changed

    def _settle_interrupted(self, reply: _Reply) -> bool:
        """Account for a reply cut off before it finished, right away, so the next reply
        (often already starting) sees it: what it got to say goes in the history, or, if
        it said nothing, what it was answering goes back to be answered next. Returns
        whether it changed either, which a reply started earlier didn't see."""
        if reply.settled or not reply.confirmed.is_set() or reply.fixed_text is not None:
            return False
        reply.settled = True
        if not reply.acted:
            self._heard.insert(0, reply.prompt)
            return True
        heard = reply.heard if reply.heard is not None else reply.heard_text(self.speaker.played)
        self._log(f"coolton said: {heard} [interrupted]" if heard else "coolton said: [interrupted]")
        self._add_history([
            ModelRequest(parts=[UserPromptPart(content=reply.prompt)]),
            ModelResponse(parts=[TextPart(content=f"{heard} [interrupted]".strip())]),
        ])
        return True

    async def _run_reply(self, reply: _Reply) -> None:
        try:
            if reply.fixed_text is not None:
                parser = ReplyParser()
                for action in parser.feed(reply.fixed_text) + parser.finish():
                    await self._act(reply, action)
                new_messages = None
            else:
                new_messages = await self._generate(reply)
            await reply.confirmed.wait()
            await self.voice.flush()
            await self._played(reply)
            if reply.sentences:
                self._last_spoke = time.monotonic()
                self._log("coolton said: " + " ".join(text for text, _ in reply.sentences))
            if new_messages:
                self._add_history(new_messages)
            if reply.leave:
                asyncio.ensure_future(self.stop("asked to leave"))
        except asyncio.CancelledError:
            self._settle_interrupted(reply)
            raise
        except Exception:
            logger.exception("Huddle reply failed")
            if reply.confirmed.is_set() and not reply.acted:
                self._speak("Sorry, something went wrong on my end.")
        finally:
            if self._reply is reply:
                self._reply = None

    async def _played(self, reply: _Reply) -> None:
        """Wait until everything the reply said has been played. If its audio stops coming
        for too long (a socket that died without saying so), give up on the rest rather
        than block every later reply."""
        progress = (reply.audio_index, self.speaker.enqueued, self.speaker.played)
        since = time.monotonic()
        while reply.unflushed or self.speaker.busy:
            await asyncio.sleep(0.05)
            now = (reply.audio_index, self.speaker.enqueued, self.speaker.played)
            if now != progress or self.speaker.paused:  # paused on purpose: someone's talking
                progress, since = now, time.monotonic()
            elif time.monotonic() - since > _TTS_STALL_SECONDS:
                logger.warning("Huddle speech stalled; dropping the rest of the reply's audio")
                reply.audio_index = len(reply.sentences)
                self.speaker.clear()
                return

    async def _generate(self, reply: _Reply):
        """Stream the model's reply into actions, trying the next model if one fails before
        the reply did anything. Returns the run's new messages."""
        from agent import langfuse_tracing

        deps = VoiceDeps(session=self, confirmed=reply.confirmed, user_id=reply.user_id)
        with langfuse_tracing.run(name="huddle reply", user_id=reply.user_id or self.requester_id,
                                  channel_id=self.channel_id, thread_ts=self.thread_ts, tags=["huddle"]):
            return await self._generate_with(deps, reply)

    async def _generate_with(self, deps: VoiceDeps, reply: _Reply):
        error: Exception | None = None
        for name, model in self.models:
            parser = ReplyParser()
            try:
                result = None
                async with voice_agent.run_stream_events(
                    reply.prompt, message_history=self.history, model=model, deps=deps,
                    model_settings=_MODEL_SETTINGS,
                ) as events:
                    async for event in events:
                        delta = _text_delta(event)
                        if delta:
                            for action in parser.feed(delta):
                                await self._act(reply, action)
                        elif isinstance(event, PartEndEvent) and isinstance(event.part, TextPart):
                            for action in parser.end_part():
                                await self._act(reply, action)
                        elif isinstance(event, AgentRunResultEvent):
                            result = event.result
                for action in parser.finish():
                    await self._act(reply, action)
                return result.new_messages() if result is not None else None
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if reply.acted:
                    raise
                logger.warning("Huddle reply on %s failed, trying the next model: %s", name, e)
                error = e
        raise error or RuntimeError("no model available for the huddle")

    async def _act(self, reply: _Reply, action: tuple[str, str]) -> None:
        kind, text = action
        if kind == "silent":
            return
        await reply.confirmed.wait()
        reply.acted = True
        if kind == "say":
            reply.sentences.append([text, None])
            await self.voice.say(text)
        elif kind == "chat":
            self._log(f"coolton posted in the thread: {text}")
            await self._post(text)
        elif kind == "leave":
            reply.leave = True

    def _on_tts_audio(self, pcm: bytes) -> None:
        reply = self._reply
        if reply is None or not reply.unflushed:
            return
        sentence = reply.sentences[reply.audio_index]
        if sentence[1] is None:
            sentence[1] = self.speaker.enqueued
        self.speaker.play(pcm)

    def _on_tts_flushed(self, sentences: int) -> None:
        reply = self._reply
        if reply is not None and reply.unflushed:
            reply.audio_index = min(len(reply.sentences), reply.audio_index + sentences)

    def _add_history(self, messages: list) -> None:
        # A new list, not extended in place: a speculative reply may be reading the old one.
        self.history = self.history + messages
        if len(self.history) > _HISTORY_MESSAGES:
            # Cut where a new user prompt starts, so no tool call loses its result.
            for i in range(len(self.history) - _HISTORY_MESSAGES * 3 // 4, len(self.history)):
                message = self.history[i]
                if isinstance(message, ModelRequest) and any(isinstance(p, UserPromptPart) for p in message.parts):
                    self.history = self.history[i:]
                    break

    async def _work(self) -> None:
        """Answers typed messages and finished tasks, one reply at a time, when nobody's
        talking and coolton isn't already."""
        while True:
            line, user_id = await self._queue.get()
            while self._reply is not None or self._speculative is not None or self._barge or self._user_talking:
                await asyncio.sleep(0.1)
            lines = [line]
            while not self._queue.empty():
                more, more_user = self._queue.get_nowait()
                lines.append(more)
                user_id = more_user or user_id
            reply = self._start_reply(lines, user_id, confirmed=True)
            await asyncio.wait({reply.task})

    # -- delegating --------------------------------------------------------------------

    def delegate(self, tasks: list[tuple[str, str]], user_id: str | None) -> int:
        """Start subagents in the background (voice_agent's tools) and return the task's
        number; the result comes back through the queue as a new message. Raises
        usage_budget.OverBudget, starting nothing, when its person's budget is used up."""
        from agent import usage_budget
        from agent.background_jobs_poller import AUTOMATED_USER_ID
        from agent.deps import AgentDeps
        from agent.subagents import delegate_many
        from agent.turn_guard import TurnGuard

        person = user_id or self.requester_id
        # Runs on coolton's models whatever BYOK endpoint they have (see below), so that
        # doesn't exempt them.
        if usage_budget.over_token_budget(person):
            raise usage_budget.OverBudget(
                f"<@{person}> has used today's coolton budget ({usage_budget.token_budget():,} tokens); "
                "it resets at midnight UTC")
        self._task_seq += 1
        number = self._task_seq
        # Anyone in the call can ask, and coolton can't always tell who did: a task runs as
        # no one (no personal MCP tools, BYOK endpoint or admin rights: its turn guard counts
        # as steered by others, and it doesn't get HUDDLE_EXCLUDED_TOOLS), on behalf of the
        # speaker, else the requester, for budget and credit.
        deps = AgentDeps(
            client=self.client, user_id=AUTOMATED_USER_ID, on_behalf_of=person,
            channel_id=self.channel_id, thread_ts=self.thread_ts, message_ts=self.thread_ts,
            run_started_at=time.time(), request_text=tasks[0][1],
            turn_guard=TurnGuard(steered_by_other=person), excluded_tools=HUDDLE_EXCLUDED_TOOLS,
        )
        self._delegations += 1
        self._log(f"[task {number} started] " + "; ".join(f"{target}: {task[:300]}" for target, task in tasks))
        future = self.loop.run_in_executor(
            self._executor, delegate_many, [(target, task + _TASK_NOTE) for target, task in tasks], deps,
        )
        future.add_done_callback(functools.partial(self._delegation_done, number))
        return number

    def _delegation_done(self, number: int, future) -> None:
        self._delegations -= 1
        try:
            result, status = future.result(), "finished"
        except Exception as e:
            result, status = f"Error: {e}", "failed"
        if len(result) > _RESULT_CHARS:
            result = result[:_RESULT_CHARS] + "\n[cut]"
        self._log(f"[task {number} {status}] {result[:1500]}")
        if self._stopping:
            if self._quiet:
                return
            asyncio.ensure_future(self._post(f"task {number} {status} after I left the huddle:\n{result[:3000]}"))
            return
        self._queue.put_nowait((f"[task {number} {status}]\n{result}", None))

    # -- video ---------------------------------------------------------------------------

    def desktop_active(self) -> None:
        """A tool used the thread's desktop: show it as coolton's video until it's idle."""
        self._desktop_seen = time.monotonic()
        if self._capture is None and not self._stopping:
            track = DesktopTrack()
            self._capture = DesktopCapture(self.channel_id, self.thread_ts, track)
            self._capture.start()
            asyncio.ensure_future(self.chime.set_video(track))

    async def _stop_video(self) -> None:
        capture, self._capture = self._capture, None
        if capture is not None:
            capture.stop()
            await self.chime.set_video(None)

    async def _housekeeping(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            if self.attendees.others:
                self._seen_others = True
                self._alone_since = None
            elif not self._seen_others:
                # Chime hasn't said who's here (yet): never take that for being alone, except
                # in a huddle coolton started itself that nobody has come to.
                if self.started and self._joined_at and time.time() - self._joined_at > NOBODY_CAME_SECONDS:
                    asyncio.ensure_future(self.stop("nobody joined"))
                    return
            elif self._alone_since is None:
                self._alone_since = now
            elif now - self._alone_since > ALONE_SECONDS:
                asyncio.ensure_future(self.stop("everyone else left"))
                return
            if self._capture is not None and not self._delegations and now - self._desktop_seen > VIDEO_LINGER_SECONDS:
                await self._stop_video()
            if now - self._last_save > _TRANSCRIPT_SAVE_SECONDS:
                await self._save_transcript()

    # -- remembering the call ------------------------------------------------------------

    def _log(self, line: str) -> None:
        self._transcript.append(f"{time.strftime('%H:%M', time.gmtime())} {line}")

    @property
    def _record_header(self) -> str:
        joined = time.strftime("%Y-%m-%d at %H:%M:%S", time.gmtime(self._joined_at or 0))
        return f"[Transcript of the Slack huddle (a voice call) you joined from this thread on {joined} UTC."

    def _transcript_record(self, lines: list[str]) -> ModelRequest:
        text = "\n".join(lines)
        if len(text) > _TRANSCRIPT_CHARS:
            text = "[earlier part cut]\n" + text[-_TRANSCRIPT_CHARS:]
        return ModelRequest(parts=[UserPromptPart(content=(
            f"{self._record_header} It's your memory of the call. [voice] lines were said out loud "
            "(speech-to-text, so a word may be misheard), [chat] lines were typed in this thread during "
            "the call, \"coolton said\" is what you said, and [task] lines are work your subagents "
            "did.]\n" + text
        ))])

    async def _save_transcript(self) -> None:
        if self._joined_at is None or len(self._transcript) == self._transcript_saved:
            return
        lines = list(self._transcript)
        self._last_save = time.monotonic()
        try:
            await self.loop.run_in_executor(None, self._write_transcript, lines)
            self._transcript_saved = len(lines)
        except Exception as e:
            logger.warning("Couldn't save the huddle transcript: %s", e)

    def _write_transcript(self, lines: list[str]) -> None:
        """The thread's stored history, with this call's transcript (replacing an earlier
        save of it) at the end. last_seen_ts starts at the thread's root when the thread had
        no history, so the next turn there still reads the thread's messages."""
        from thread_context import conversation_store

        header = self._record_header
        with conversation_store.hold(self.channel_id, self.thread_ts):
            stored = conversation_store.get_history(self.channel_id, self.thread_ts) or []
            kept = [
                message for message in stored
                if not (isinstance(message, ModelRequest) and any(
                    isinstance(part, UserPromptPart) and isinstance(part.content, str)
                    and part.content.startswith(header) for part in message.parts))
            ]
            conversation_store.set_history(
                self.channel_id, self.thread_ts, [*kept, self._transcript_record(lines)],
                last_seen_ts=self.thread_ts,
            )

    # -- Slack ---------------------------------------------------------------------------

    def _on_signal(self, frame) -> None:
        self.attendees.handle(frame)
        for attendee in self.attendees.others:
            self._learn_name(self.attendees.user_id(attendee))

    def _learn_name(self, user_id: str | None) -> None:
        """Look a name up in the background (a turn said meanwhile is "someone")."""
        if user_id and user_id not in self._names and user_id not in self._looking_up:
            self._looking_up.add(user_id)
            asyncio.ensure_future(self._name(user_id))

    async def _name(self, user_id: str) -> str:
        if user_id in self._names:
            return self._names[user_id]

        def lookup() -> str:
            try:
                user = self.client.users_info(user=user_id).get("user") or {}
                profile = user.get("profile") or {}
                from agent.display_names import safe_name

                return safe_name(profile.get("display_name") or profile.get("real_name") or user.get("name"),
                                 fallback=user_id)
            except Exception:
                return user_id

        self._names[user_id] = await self.loop.run_in_executor(None, lookup)
        self._looking_up.discard(user_id)
        return self._names[user_id]

    async def _post(self, text: str) -> None:
        from agent.mentions import defuse_mass_mentions
        from agent.redact import redact
        from agent.writing_style import strip_em_dashes

        text = defuse_mass_mentions(strip_em_dashes(redact(text, context="huddle chat")))

        def post():
            try:
                self.client.chat_postMessage(channel=self.channel_id, thread_ts=self.thread_ts, text=text)
            except Exception as e:
                logger.warning("Couldn't post in the huddle thread: %s", e)

        await self.loop.run_in_executor(None, post)
