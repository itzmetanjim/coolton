"""agent.voice_clips: Slack voice and video clips as text for the model."""

import base64
from unittest.mock import Mock, patch

import pytest

from agent import usage_budget, voice_clips


class _Resp:
    def __init__(self, status=200, content=b"", payload=None, text=""):
        self.status_code = status
        self.content = content
        self.text = text
        self._payload = payload

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _deepgram_says(text, calls):
    def post(url, params=None, data=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "data": data, "headers": headers})
        return _Resp(payload={"results": {"channels": [{"alternatives": [{"transcript": text}]}]}})
    return post


def _clip(**extra):
    return {
        "id": "F1", "mimetype": "audio/webm", "subtype": "slack_audio", "media_display_type": "audio",
        "duration_ms": 42_000, "url_private_download": "https://files.slack.com/files-pri/T1-F1/download/clip.webm",
        **extra,
    }


@pytest.fixture
def client():
    c = Mock()
    c.token = "xoxb-test"
    return c


@pytest.fixture
def deepgram(monkeypatch):
    """Deepgram set up and answering "can you check my repo"; downloads return audio bytes.
    Everyone has opted in except UNOTOPTED."""
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test")
    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: user_id != "UNOTOPTED")
    calls = []
    downloads = []

    def get(url, headers=None, timeout=None, stream=False):
        downloads.append(url)
        return _Resp(content=b"OPUS-AUDIO")

    monkeypatch.setattr(voice_clips.requests, "post", _deepgram_says("can you check my repo", calls))
    monkeypatch.setattr(voice_clips.requests, "get", get)
    return calls, downloads


def test_slacks_own_transcript_is_used_without_calling_deepgram(client, deepgram):
    calls, downloads = deepgram
    clip = _clip(transcription={"status": "complete", "preview": {"content": "hey coolton what's up", "has_more": False}})

    note = voice_clips.notes_for(client, {"user": "U1", "files": [clip]})

    assert note == "\n\n[voice clip F1 (0:42), transcript by Slack: hey coolton what's up]"
    assert calls == [] and downloads == []
    assert usage_budget.used("U1")["transcribe_seconds"] == 0


def test_a_long_slack_transcript_is_read_in_full_from_its_vtt(client, deepgram):
    vtt = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:03.000\nfirst part\n\n2\n00:00:03.000 --> 00:00:06.000\nsecond part\n"
    clip = _clip(transcription={"status": "complete", "preview": {"content": "first", "has_more": True}},
                 vtt=base64.b64encode(vtt.encode()).decode())

    note = voice_clips.notes_for(client, {"user": "U1", "files": [clip]})

    assert "transcript by Slack: first part second part]" in note
    assert deepgram[0] == []


def test_a_clip_without_a_slack_transcript_goes_to_deepgram_opted_out_and_is_charged(client, deepgram):
    calls, downloads = deepgram

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip(transcription={"status": "processing"})]})

    assert note == "\n\n[voice clip F1 (0:42), transcript by Deepgram: can you check my repo]"
    assert downloads == ["https://files.slack.com/files-pri/T1-F1/download/clip.webm"]
    assert len(calls) == 1
    assert calls[0]["data"] == b"OPUS-AUDIO"
    assert calls[0]["params"]["mip_opt_out"] == "true"
    assert calls[0]["headers"]["Authorization"] == "Token dg-test"
    assert usage_budget.used("U1")["transcribe_seconds"] == 42


def test_a_cached_transcript_is_not_paid_for_twice(client, deepgram):
    calls, _ = deepgram
    msg = {"user": "U1", "files": [_clip()]}

    first = voice_clips.notes_for(client, msg)
    second = voice_clips.notes_for(client, msg)

    assert first == second
    assert "can you check my repo" in second
    assert len(calls) == 1
    assert usage_budget.used("U1")["transcribe_seconds"] == 42


def test_a_clip_over_five_minutes_is_not_sent(client, deepgram):
    calls, downloads = deepgram

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip(duration_ms=301_000)]})

    assert note == "\n\n[voice clip F1 (5:01): not transcribed, it's longer than 5 minutes]"
    assert calls == [] and downloads == []


def test_a_person_over_their_clip_budget_is_refused(client, deepgram, monkeypatch):
    calls, _ = deepgram
    monkeypatch.setenv("COOLTON_DAILY_TRANSCRIBE_MINUTES", "1")
    usage_budget.record_transcribe("U1", 30)

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip()]})  # 30 s + 42 s > 60 s

    assert "not transcribed, today's voice clip budget for this person (1 min) is used up" in note
    assert calls == []
    # Admins have no budget.
    usage_budget.record_transcribe("UADMIN1", 600)
    assert "transcript by Deepgram" in voice_clips.notes_for(client, {"user": "UADMIN1", "files": [_clip(id="F2")]})


def test_clips_from_banned_people_and_bots_are_not_sent(client, deepgram, monkeypatch):
    calls, _ = deepgram
    monkeypatch.setattr("agent.ban_store.is_banned", lambda user_id: user_id == "UBANNED")

    banned = voice_clips.notes_for(client, {"user": "UBANNED", "files": [_clip()]})
    bot = voice_clips.notes_for(client, {"bot_id": "B1", "files": [_clip()]})
    # A bot's message carries its bot user's U id as `user` too.
    bot_user = voice_clips.notes_for(client, {"bot_id": "B2", "user": "UBOTUSER", "files": [_clip(id="F2")]})
    bot_message = voice_clips.notes_for(
        client, {"subtype": "bot_message", "user": "UBOTUSER", "files": [_clip(id="F3")]})

    assert "not transcribed, its sender is banned" in banned
    assert "not transcribed, it wasn't posted by a person" in bot
    assert "not transcribed, it wasn't posted by a person" in bot_user
    assert "not transcribed, it wasn't posted by a person" in bot_message
    assert calls == []
    assert usage_budget.used("UBOTUSER")["transcribe_seconds"] == 0


def test_someone_who_never_opted_in_keeps_their_voice_away_from_deepgram(client, deepgram):
    """Their clip earlier in a thread someone else asked about: Slack's transcript is
    fine (it's text, like their messages), but their audio isn't sent anywhere."""
    calls, downloads = deepgram
    with_transcript = _clip(id="F2", transcription={
        "status": "complete", "preview": {"content": "ship it", "has_more": False}})

    refused = voice_clips.notes_for(client, {"user": "UNOTOPTED", "files": [_clip()]})
    from_slack = voice_clips.notes_for(client, {"user": "UNOTOPTED", "files": [with_transcript]})

    assert refused == "\n\n[voice clip F1 (0:42): not transcribed, its sender hasn't opted in to coolton's policy]"
    assert from_slack == "\n\n[voice clip F2 (0:42), transcript by Slack: ship it]"
    assert calls == [] and downloads == []
    assert usage_budget.used("UNOTOPTED")["transcribe_seconds"] == 0


def test_a_clip_too_big_to_download_is_not_sent(client, deepgram, monkeypatch):
    calls, _ = deepgram
    monkeypatch.setattr(voice_clips, "MAX_CLIP_BYTES", 4)

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip()]})  # b"OPUS-AUDIO" is 10 bytes

    assert note.endswith("not transcribed, the file couldn't be downloaded]")
    assert calls == []
    assert usage_budget.used("U1")["transcribe_seconds"] == 0


def test_a_full_slack_transcript_is_fetched_only_once(client, deepgram):
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nthe whole thing\n"
    client.files_info.return_value = {"ok": True, "file": {"id": "F1", "vtt": base64.b64encode(vtt.encode()).decode()}}
    msg = {"user": "U1", "files": [_clip(transcription={"status": "complete", "preview": {"content": "the", "has_more": True}})]}

    first = voice_clips.notes_for(client, msg)
    second = voice_clips.notes_for(client, msg)

    assert first == second == "\n\n[voice clip F1 (0:42), transcript by Slack: the whole thing]"
    client.files_info.assert_called_once_with(file="F1")
    assert deepgram[0] == []


def test_a_deleted_file_is_not_looked_up(client, deepgram):
    tombstone = {"id": "F7", "mode": "tombstone"}

    assert voice_clips.notes_for(client, {"user": "U1", "files": [tombstone]}) == ""
    client.files_info.assert_not_called()


def test_other_files_are_ignored(client, deepgram):
    calls, downloads = deepgram
    files = [
        {"id": "F9", "mimetype": "image/png", "name": "screenshot.png"},
        # an uploaded song: not a Slack clip, and no transcript of its own
        {"id": "F8", "mimetype": "audio/mpeg", "name": "song.mp3", "duration_ms": 200_000},
    ]

    assert voice_clips.notes_for(client, {"user": "U1", "files": files}) == ""
    assert calls == [] and downloads == []
    client.files_info.assert_not_called()


def test_a_failed_transcription_says_so_and_charges_nothing(client, deepgram, monkeypatch):
    monkeypatch.setattr(voice_clips.requests, "post", lambda *a, **k: _Resp(status=500))

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip()]})

    assert note.endswith("not transcribed, the transcription service failed]")
    assert usage_budget.used("U1")["transcribe_seconds"] == 0
    assert voice_clips._cached("F1") is None


def test_the_bot_token_is_never_sent_off_slack(client, deepgram):
    _, downloads = deepgram

    note = voice_clips.notes_for(client, {"user": "U1", "files": [_clip(url_private_download="https://evil.example/x")]})

    assert "couldn't be downloaded" in note
    assert downloads == []


def test_an_empty_dm_with_a_clip_becomes_a_turn_about_what_it_says(client, deepgram, monkeypatch):
    from listeners.events.message import handle_message

    monkeypatch.setattr("agent.policy_consent.has_consent", lambda user_id: True)
    monkeypatch.setattr("agent.policy_consent.user_is_in_policy_channel", lambda client, user_id: False)
    context = Mock(channel_id="D1", user_id="U1", user_token=None)
    event = {"type": "message", "subtype": "file_share", "channel_type": "im", "text": "", "ts": "5.0",
             "channel": "D1", "user": "U1", "files": [_clip()]}

    with patch("listeners.events.message.run_agent_turn") as run_turn, \
         patch("listeners.events.shared.is_run_active", return_value=False):
        handle_message(client=client, context=context, event=event, logger=Mock(), say=Mock(),
                       say_stream=Mock(), set_status=None)

    run_turn.assert_called_once()
    assert run_turn.call_args.kwargs["text"].strip() == (
        "[voice clip F1 (0:42), transcript by Deepgram: can you check my repo]")


def test_no_clip_is_transcribed_before_the_person_opts_in(client, deepgram, monkeypatch):
    from listeners.events.message import handle_message

    calls, downloads = deepgram
    monkeypatch.setattr("agent.policy_consent.ensure_consent", lambda *a, **k: False)
    context = Mock(channel_id="D1", user_id="U1", user_token=None)
    event = {"type": "message", "subtype": "file_share", "channel_type": "im", "text": "", "ts": "5.0",
             "channel": "D1", "user": "U1", "files": [_clip()]}

    with patch("listeners.events.message.run_agent_turn") as run_turn:
        handle_message(client=client, context=context, event=event, logger=Mock(), say=Mock(),
                       say_stream=Mock(), set_status=None)

    run_turn.assert_not_called()
    assert calls == [] and downloads == []


def test_a_clip_earlier_in_the_thread_is_in_its_history(client, deepgram):
    from thread_context.thread_history import build_thread_context

    client.conversations_replies.return_value = {"ok": True, "response_metadata": {}, "messages": [
        {"ts": "1.0", "user": "U2", "text": "", "files": [_clip(
            transcription={"status": "complete", "preview": {"content": "the build broke again", "has_more": False}})]},
    ]}
    client.users_info.return_value = {"ok": True, "user": {"profile": {"display_name": "Sam"}}}

    history = build_thread_context(client, "C1", "1.0")

    assert history is not None
    assert "[voice clip F1 (0:42), transcript by Slack: the build broke again]" in history[0].parts[0].content
    assert deepgram[0] == []


def test_vtt_text_keeps_only_the_words():
    vtt = ("WEBVTT\n\nNOTE made by slack\nignore me\n\n00:00.000 --> 00:01.500\n<v Sam>hello</v> there\n\n"
           "00:01.500 --> 00:03.000 align:start\nsecond line\n")
    assert voice_clips._vtt_text(vtt) == "hello there second line"
