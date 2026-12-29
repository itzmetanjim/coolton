"""What a Slack voice or video clip says, as text for the model.

A clip recorded in Slack (mostly on phones) reached coolton only as an attachment name,
so a voice message to it went unanswered or was answered blind. notes_for(client, msg)
turns each clip on a message into a line like

    [voice clip F123 (0:42), transcript by Slack: ...]

for the message being answered (listeners.events) and for earlier messages in the same
thread (thread_context.thread_history). Callers only use it for the thread or DM coolton
is answering in, after the person's opt-in, so RFC 2i tags (agent.rfc_tags.context_allowed)
and consent are already applied.

Slack's own transcript is used when it has one (it costs nothing). Otherwise a clip Slack
recorded (subtype slack_audio/slack_video) of at most MAX_CLIP_SECONDS is sent to
Deepgram's prerecorded API, with model-improvement use opted out, and its length is
charged to whoever posted it (agent.usage_budget). Only a person who has opted in to
coolton's policy (agent.policy_consent) has their voice sent: not someone else in the
thread who never has, not a banned person, not a bot. Transcripts coolton had to fetch
or pay for are cached by file id (in a file only this user can read), so rebuilding a
thread's history never fetches or pays for the same clip twice.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time

import requests

from agent.json_file import load_json, save_json

logger = logging.getLogger(__name__)

CACHE_FILE = "voice_clip_transcripts.json"
CACHE_LIMIT = 500
MAX_CLIP_SECONDS = 5 * 60
MAX_CLIP_BYTES = 100 * 1024 * 1024
MAX_TRANSCRIPT_CHARS = 4000
MAX_CLIPS_PER_MESSAGE = 3
MAX_FILES_PER_MESSAGE = 10  # Slack's own limit; bounds the files.info calls per message
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
DEEPGRAM_PARAMS = {"model": "nova-3", "smart_format": "true", "detect_language": "true", "mip_opt_out": "true"}
_SLACK_CLIP_SUBTYPES = {"slack_audio", "slack_video"}
_USER_RE = re.compile(r"^[UW][A-Z0-9]+$")
# A file deleted since, or past a free workspace's history limit: nothing to read.
_GONE_MODES = {"tombstone", "hidden_by_limit"}

_lock = threading.Lock()


def is_clip(file: dict) -> bool:
    """An audio or video file: a Slack clip, or anything Slack has a transcript for."""
    mimetype = (file.get("mimetype") or "").lower()
    return (
        mimetype.startswith(("audio/", "video/"))
        or file.get("subtype") in _SLACK_CLIP_SUBTYPES
        or file.get("media_display_type") in ("audio", "video")
    )


def _clip_seconds(file: dict) -> float | None:
    try:
        return float(file["duration_ms"]) / 1000
    except (KeyError, TypeError, ValueError):
        return None


def _length(seconds: float | None) -> str:
    if seconds is None:
        return ""
    total = int(round(seconds))
    return f" ({total // 60}:{total % 60:02d})"


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_TRANSCRIPT_CHARS else text[:MAX_TRANSCRIPT_CHARS].rstrip() + "…"


# --- cache -----------------------------------------------------------------------------

def _cached(file_id: str) -> dict | None:
    with _lock:
        entry = load_json(CACHE_FILE).get(file_id)
    return entry if isinstance(entry, dict) and isinstance(entry.get("text"), str) else None


def _remember(file_id: str, text: str, source: str) -> None:
    with _lock:
        data = load_json(CACHE_FILE)
        data[file_id] = {"text": text, "source": source, "at": time.time()}
        if len(data) > CACHE_LIMIT:
            newest = sorted(data.items(), key=lambda kv: (kv[1] or {}).get("at", 0) if isinstance(kv[1], dict) else 0)
            data = dict(newest[-CACHE_LIMIT:])
        save_json(CACHE_FILE, data, private=True)


# --- Slack's own transcript ------------------------------------------------------------

_VTT_TIMING = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?[.,]\d{3}\s+-->")


def _vtt_text(vtt: str) -> str:
    """The spoken words of a WebVTT file: no header, cue ids, timings or notes."""
    lines, skip_block = [], False
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line:
            skip_block = False
            continue
        if skip_block or line.startswith("WEBVTT"):
            continue
        if line.startswith(("NOTE", "STYLE", "REGION")):
            skip_block = True
            continue
        if _VTT_TIMING.match(line) or line.isdigit():
            continue
        lines.append(re.sub(r"<[^>]+>", "", line))
    return " ".join(lines).strip()


def _vtt_of(client, file: dict) -> str:
    """The text of a file's `vtt` field: a VTT file's URL on Slack, the VTT itself, or
    the VTT base64-encoded. "" if there's none or it can't be read."""
    from agent.tools.slack_file_download import is_slack_host

    vtt = file.get("vtt")
    if not isinstance(vtt, str) or not vtt.strip():
        return ""
    if vtt.startswith("https://"):
        token = getattr(client, "token", None)
        if not token or not is_slack_host(vtt):
            return ""
        try:
            resp = requests.get(vtt, headers={"Authorization": f"Bearer {token}"}, timeout=20)
            if resp.status_code != 200:
                return ""
            vtt = resp.text
        except requests.RequestException:
            return ""
    elif not vtt.lstrip().startswith("WEBVTT"):
        try:
            vtt = base64.b64decode(vtt, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return ""
    return _vtt_text(vtt) if vtt.lstrip().startswith("WEBVTT") else ""


def slack_transcript(client, file: dict) -> str:
    """Slack's own transcript of a clip, or "" if it has none (yet)."""
    transcription = file.get("transcription") or {}
    if not isinstance(transcription, dict) or transcription.get("status") != "complete":
        return ""
    preview = transcription.get("preview") or {}
    text = (preview.get("content") or "").strip() if isinstance(preview, dict) else ""
    if isinstance(preview, dict) and preview.get("has_more"):
        full = _vtt_of(client, file)
        if not full and file.get("id"):
            try:
                info = client.files_info(file=file["id"])
                full = _vtt_of(client, info.get("file") or {})
            except Exception:
                logger.warning("files.info failed for clip %s", file.get("id"), exc_info=True)
        if full:
            # Fetched, unlike the preview: kept so a history rebuild doesn't fetch it again.
            if file.get("id"):
                _remember(file["id"], full, "Slack")
            return full
        if text:
            return text + " …(Slack's preview; the rest of the transcript couldn't be read)"
    return text


# --- Deepgram ---------------------------------------------------------------------------

def _download(client, file: dict) -> bytes | None:
    from agent.tools.slack_file_download import is_slack_host

    token = getattr(client, "token", None)
    url = file.get("url_private_download") or file.get("url_private")
    if not token or not url or not is_slack_host(url):
        return None
    try:
        with requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=(10, 60), stream=True) as resp:
            if resp.status_code != 200:
                return None
            # Streamed with a cap: a five-minute video can be big, and its size isn't known up front.
            audio = bytearray()
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                audio.extend(chunk)
                if len(audio) > MAX_CLIP_BYTES:
                    logger.warning("Clip %s is over %d bytes; not transcribed", file.get("id"), MAX_CLIP_BYTES)
                    return None
    except requests.RequestException:
        logger.warning("Couldn't download clip %s", file.get("id"), exc_info=True)
        return None
    return bytes(audio) or None


def deepgram_transcript(audio: bytes, mimetype: str) -> str | None:
    """Deepgram's transcript of a recording, or None if it failed."""
    key = os.environ.get("DEEPGRAM_API_KEY", "")
    if not key:
        return None
    try:
        resp = requests.post(
            DEEPGRAM_URL, params=DEEPGRAM_PARAMS, data=audio, timeout=120,
            headers={"Authorization": f"Token {key}", "Content-Type": mimetype or "application/octet-stream"},
        )
        if resp.status_code != 200:
            logger.warning("Deepgram transcription failed: HTTP %s", resp.status_code)
            return None
        channels = (resp.json().get("results") or {}).get("channels") or []
        alternatives = (channels[0].get("alternatives") or []) if channels else []
        return (alternatives[0].get("transcript") or "").strip() if alternatives else ""
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        logger.warning("Deepgram transcription failed", exc_info=True)
        return None


# --- one clip ---------------------------------------------------------------------------

def _full_file(client, file: dict) -> dict:
    """The file object with its fields: a message event sometimes carries only the id."""
    if file.get("mimetype") or file.get("transcription") or not file.get("id") or file.get("mode") in _GONE_MODES:
        return file
    try:
        return {**file, **((client.files_info(file=file["id"]).get("file")) or {})}
    except Exception:
        logger.warning("files.info failed for %s", file.get("id"), exc_info=True)
        return file


def note_for(client, file: dict, sender: str) -> str:
    """The line describing what one clip says, or "" for a file that isn't a clip."""
    file = _full_file(client, file)
    if not is_clip(file):
        return ""
    file_id = file.get("id") or "?"
    kind = "video" if (file.get("mimetype") or "").startswith("video/") or file.get("subtype") == "slack_video" else "voice"
    seconds = _clip_seconds(file)
    label = f"{kind} clip {file_id}{_length(seconds)}"

    cached = _cached(file_id) if file.get("id") else None
    if cached is not None:
        return f"[{label}, transcript by {cached.get('source', 'Deepgram')}: {_clip(cached['text']) or '(no speech)'}]"

    text = slack_transcript(client, file)
    if text:
        return f"[{label}, transcript by Slack: {_clip(text)}]"
    if file.get("subtype") not in _SLACK_CLIP_SUBTYPES:
        return ""  # an uploaded recording or song: left to get_slack_file, not transcribed

    reason = _deepgram_refusal(file, sender, seconds)
    if reason:
        return f"[{label}: not transcribed, {reason}]"
    audio = _download(client, file)
    if audio is None:
        return f"[{label}: not transcribed, the file couldn't be downloaded]"
    text = deepgram_transcript(audio, (file.get("mimetype") or "").lower())
    if text is None:
        return f"[{label}: not transcribed, the transcription service failed]"
    from agent import usage_budget

    usage_budget.record_transcribe(sender, seconds or 0)
    if file.get("id"):
        _remember(file_id, text, "Deepgram")
    return f"[{label}, transcript by Deepgram: {_clip(text) or '(no speech)'}]"


def _deepgram_refusal(file: dict, sender: str, seconds: float | None) -> str:
    """Why this clip won't be sent to Deepgram, or "" if it can be."""
    if not os.environ.get("DEEPGRAM_API_KEY"):
        return "transcription isn't set up on this server"
    if seconds is None:
        return "its length is unknown"
    if seconds > MAX_CLIP_SECONDS:
        return f"it's longer than {MAX_CLIP_SECONDS // 60} minutes"
    if not _USER_RE.match(sender or ""):
        return "it wasn't posted by a person"
    from agent.ban_store import is_banned

    if is_banned(sender):
        return "its sender is banned from coolton"
    from agent.policy_consent import has_consent

    # Someone else's clip earlier in a thread: their voice only goes to Deepgram if they
    # opted in themselves (the person asking did, which doesn't cover anyone else).
    if not has_consent(sender):
        return "its sender hasn't opted in to coolton's policy"
    from agent import usage_budget

    return usage_budget.transcribe_refusal(sender, seconds)


def notes_for(client, msg: dict) -> str:
    """Every clip on a message as text to append to it ("" if it has none). Never raises."""
    files = [f for f in (msg.get("files") or []) if isinstance(f, dict)][:MAX_FILES_PER_MESSAGE]
    if not files:
        return ""
    # A bot's message carries its bot user's id in `user` too: not a person's clip.
    is_bot = bool(msg.get("bot_id")) or msg.get("subtype") == "bot_message"
    sender = "" if is_bot else (msg.get("user") or "")
    notes = []
    for file in files:
        if len(notes) >= MAX_CLIPS_PER_MESSAGE:
            break
        try:
            note = note_for(client, file, sender)
        except Exception:
            logger.exception("Couldn't read clip %s", file.get("id"))
            continue
        if note:
            notes.append(note)
    return "".join(f"\n\n{note}" for note in notes)
