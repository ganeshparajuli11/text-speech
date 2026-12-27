"""
Voice engine shared by the web app (app.py) and the command line (main.py).

Microsoft's free Edge voices no longer accept custom SSML, so "tone" is built
from what they do accept: a voice plus rate / pitch / volume per piece of text.
This module turns a marked-up script into small "jobs" (one voice + one tone +
up to ~1,400 characters each) and silences between them, which is what makes
long narration sound paced and natural instead of one flat read.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
from dataclasses import dataclass, field, asdict
from typing import Any

import edge_tts
import httpx

STORY_VOICES: list[dict[str, str]] = [
    {"ShortName": "en-US-AndrewMultilingualNeural", "Gender": "Male", "Note": "Warm, natural, best all-round male"},
    {"ShortName": "en-US-BrianMultilingualNeural", "Gender": "Male", "Note": "Casual, friendly storyteller"},
    {"ShortName": "en-US-ChristopherNeural", "Gender": "Male", "Note": "Deep, serious, dramatic"},
    {"ShortName": "en-US-GuyNeural", "Gender": "Male", "Note": "Classic narrator"},
    {"ShortName": "en-US-EricNeural", "Gender": "Male", "Note": "Calm, mature"},
    {"ShortName": "en-US-RogerNeural", "Gender": "Male", "Note": "Older, lively"},
    {"ShortName": "en-US-SteffanNeural", "Gender": "Male", "Note": "Clear, steady"},
    {"ShortName": "en-GB-RyanNeural", "Gender": "Male", "Note": "British male"},
    {"ShortName": "en-US-AvaMultilingualNeural", "Gender": "Female", "Note": "Warm, expressive, best all-round female"},
    {"ShortName": "en-US-EmmaMultilingualNeural", "Gender": "Female", "Note": "Bright, cheerful, young"},
    {"ShortName": "en-US-JennyNeural", "Gender": "Female", "Note": "Friendly, soft"},
    {"ShortName": "en-US-AriaNeural", "Gender": "Female", "Note": "Confident, emotional range"},
    {"ShortName": "en-US-MichelleNeural", "Gender": "Female", "Note": "Gentle, mature"},
    {"ShortName": "en-GB-SoniaNeural", "Gender": "Female", "Note": "British female"},
    {"ShortName": "en-GB-LibbyNeural", "Gender": "Female", "Note": "British, young"},
    {"ShortName": "en-IN-NeerjaExpressiveNeural", "Gender": "Female", "Note": "Indian English, expressive"},
]

DEFAULT_CAST: dict[str, dict[str, Any]] = {
    "NARRATOR": {"voice": "en-US-AndrewMultilingualNeural", "rate": -6, "pitch": -2, "volume": 0},
    "HIM": {"voice": "en-US-BrianMultilingualNeural", "rate": -4, "pitch": -3, "volume": 0},
    "HER": {"voice": "en-US-AvaMultilingualNeural", "rate": -4, "pitch": 0, "volume": 0},
}

MOODS: dict[str, tuple[int, int, int]] = {
    "normal": (0, 0, 0),
    "calm": (-8, -2, -5),
    "soft": (-10, -2, -15),
    "romantic": (-12, -3, -10),
    "sad": (-16, -6, -12),
    "whisper": (-14, -5, -35),
    "serious": (-6, -5, 0),
    "tense": (5, -3, 0),
    "happy": (6, 4, 5),
    "excited": (12, 7, 10),
    "angry": (8, 2, 15),
}

DEFAULT_SETTINGS = {
    "paragraph_pause": 0.7,
    "speaker_pause": 0.35,
    "default_pause": 0.8,
}

MAX_CHARS = 1400

# Gemini voices are written "gemini:Sulafat". They need GEMINI_API_KEY (paid per use)
# and act from a written style instead of rate / pitch / volume.
GEMINI_PREFIX = "gemini:"
GEMINI_MAX_CHARS = 700
GEMINI_VOICES: dict[str, str] = {
    "Zephyr": "Bright", "Puck": "Upbeat", "Charon": "Informative", "Kore": "Firm",
    "Fenrir": "Excitable", "Leda": "Youthful", "Orus": "Firm", "Aoede": "Breezy",
    "Callirrhoe": "Easy-going", "Autonoe": "Bright", "Enceladus": "Breathy", "Iapetus": "Clear",
    "Umbriel": "Easy-going", "Algieba": "Smooth", "Despina": "Smooth", "Erinome": "Clear",
    "Algenib": "Gravelly", "Rasalgethi": "Informative", "Laomedeia": "Upbeat", "Achernar": "Soft",
    "Alnilam": "Firm", "Schedar": "Even", "Gacrux": "Mature", "Pulcherrima": "Forward",
    "Achird": "Friendly", "Zubenelgenubi": "Casual", "Vindemiatrix": "Gentle", "Sadachbia": "Lively",
    "Sadaltager": "Knowledgeable", "Sulafat": "Warm",
}
MOOD_STYLES: dict[str, str] = {
    "normal": "", "calm": "calm and unhurried", "soft": "soft and gentle",
    "romantic": "tender and intimate", "sad": "hurt, holding back tears", "whisper": "whispering",
    "serious": "serious and direct", "tense": "tense, on edge", "happy": "happy, smiling",
    "excited": "excited", "angry": "angry but controlled",
}


class VoiceError(RuntimeError):
    """A voice failure that trying again will not fix."""


def is_gemini(voice: str) -> bool:
    return voice.lower().startswith(GEMINI_PREFIX)


def gemini_name(voice: str) -> str:
    name = voice[len(GEMINI_PREFIX):].strip().capitalize()
    if name not in GEMINI_VOICES:
        raise VoiceError(f"Unknown Gemini voice '{name}'. Choose one of: {', '.join(GEMINI_VOICES)}.")
    return name


def style_for(cast_entry: dict[str, Any], mood: str) -> str:
    return ". ".join(p for p in (str(cast_entry.get("style") or "").strip(" ."), MOOD_STYLES.get(mood, "")) if p)

SPEAKER_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 _'.-]{0,30}?)\s*:\s*(.*)$")
TAG_RE = re.compile(r"\[(\s*pause(?:\s+[\d.]+)?\s*|[a-zA-Z]+)\]", re.IGNORECASE)


@dataclass
class Job:
    kind: str
    seconds: float = 0.0
    speaker: str = ""
    mood: str = "normal"
    text: str = ""
    voice: str = ""
    rate: str = "+0%"
    pitch: str = "+0Hz"
    volume: str = "+0%"
    style: str = ""
    paragraph: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def clean_text(text: str) -> str:
    t = text
    t = t.replace("’", "'").replace("‘", "'")
    t = t.replace("“", '"').replace("”", '"')
    t = re.sub(r"[*_#`]+", "", t)
    t = re.sub(r"\s*(—|–| -- )\s*", ", ", t)
    t = re.sub(r"\.{4,}", "...", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+(?=[\"'A-Z0-9(])", text)
    return [p.strip() for p in parts if p.strip()]


def chunk_text(text: str, max_chars: int = MAX_CHARS) -> list[str]:
    chunks: list[str] = []
    buf = ""
    for s in _sentences(text):
        while len(s) > max_chars:
            cut = max(s.rfind(", ", 0, max_chars), s.rfind(" ", 0, max_chars))
            cut = cut if cut > 0 else max_chars
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(s[: cut + 1].strip())
            s = s[cut + 1 :].strip()
        if buf and len(buf) + 1 + len(s) > max_chars:
            chunks.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}".strip()
    if buf:
        chunks.append(buf)
    return chunks


def _fmt(value: float, unit: str) -> str:
    v = int(round(value))
    return f"{'+' if v >= 0 else ''}{v}{unit}"


def tone_for(cast_entry: dict[str, Any], mood: str) -> tuple[str, str, str]:
    dr, dp, dv = MOODS.get(mood, (0, 0, 0))
    rate = max(-50, min(100, float(cast_entry.get("rate", 0)) + dr))
    pitch = max(-50, min(50, float(cast_entry.get("pitch", 0)) + dp))
    volume = max(-90, min(50, float(cast_entry.get("volume", 0)) + dv))
    return _fmt(rate, "%"), _fmt(pitch, "Hz"), _fmt(volume, "%")


def parse_script(
    script: str,
    cast: dict[str, dict[str, Any]] | None = None,
    settings: dict[str, float] | None = None,
) -> list[Job]:
    cast = {k.upper(): v for k, v in (cast or DEFAULT_CAST).items()}
    if "NARRATOR" not in cast:
        cast["NARRATOR"] = DEFAULT_CAST["NARRATOR"]
    cfg = {**DEFAULT_SETTINGS, **(settings or {})}

    jobs: list[Job] = []
    speaker = "NARRATOR"
    last_spoken_speaker: str | None = None
    paragraph = 0

    def add_pause(seconds: float) -> None:
        if seconds <= 0:
            return
        if jobs and jobs[-1].kind == "pause":
            jobs[-1].seconds = max(jobs[-1].seconds, seconds)
        elif jobs:
            jobs.append(Job(kind="pause", seconds=round(seconds, 2)))

    blocks: list[list[str]] = [[]]
    for raw in script.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if line.startswith("#"):
            continue
        if not line:
            if blocks[-1]:
                blocks.append([])
            continue
        m = SPEAKER_RE.match(line)
        if m and m.group(1).strip().upper() in cast and blocks[-1]:
            blocks.append([])
        blocks[-1].append(line)

    for block in blocks:
        if not block:
            continue
        paragraph += 1
        add_pause(cfg["paragraph_pause"])
        mood = "normal"
        text_lines: list[str] = []
        for line in block:
            m = SPEAKER_RE.match(line)
            if m and m.group(1).strip().upper() in cast:
                speaker = m.group(1).strip().upper()
                line = m.group(2)
            text_lines.append(line)
        body = " ".join(text_lines)

        pos = 0
        pieces: list[tuple[str, str]] = []
        for tm in TAG_RE.finditer(body):
            pieces.append(("text", body[pos : tm.start()]))
            pieces.append(("tag", tm.group(1).strip().lower()))
            pos = tm.end()
        pieces.append(("text", body[pos:]))

        for kind, val in pieces:
            if kind == "tag":
                if val.startswith("pause"):
                    num = val[5:].strip()
                    add_pause(float(num) if num else cfg["default_pause"])
                elif val in MOODS:
                    mood = val
                continue
            text = clean_text(val)
            if not re.search(r"[A-Za-z0-9]", text):
                continue
            if last_spoken_speaker and speaker != last_spoken_speaker:
                add_pause(cfg["speaker_pause"])
            entry = cast.get(speaker, cast["NARRATOR"])
            rate, pitch, volume = tone_for(entry, mood)
            voice = entry.get("voice") or DEFAULT_CAST["NARRATOR"]["voice"]
            gem = is_gemini(voice)
            for chunk in chunk_text(text, GEMINI_MAX_CHARS if gem else MAX_CHARS):
                jobs.append(
                    Job(kind="speech", speaker=speaker, mood=mood, text=chunk,
                        voice=voice, style=style_for(entry, mood) if gem else "",
                        rate=rate, pitch=pitch, volume=volume, paragraph=paragraph)
                )
            last_spoken_speaker = speaker

    while jobs and jobs[-1].kind == "pause":
        jobs.pop()
    return _merge_gemini(jobs)


def _merge_gemini(jobs: list[Job]) -> list[Job]:
    """Join neighbouring Gemini lines so the acting flows and fewer paid requests are made."""
    out: list[Job] = []
    for j in jobs:
        if j.kind == "speech" and is_gemini(j.voice) and out:
            gap = out[-1] if out[-1].kind == "pause" else None
            prev = out[-2] if gap and len(out) > 1 else out[-1]
            if (prev.kind == "speech" and (not gap or gap.seconds < 1)
                    and (prev.voice, prev.speaker, prev.style) == (j.voice, j.speaker, j.style)
                    and len(prev.text) + len(j.text) + 15 <= GEMINI_MAX_CHARS):
                if gap:
                    out.pop()
                prev.text += (" <short pause> " if gap else " ") + j.text
                continue
        out.append(j)
    return out


def jobs_as_dicts(jobs: list[Job]) -> list[dict[str, Any]]:
    out = []
    for j in jobs:
        d = asdict(j)
        d.pop("extra", None)
        out.append(d)
    return out


BYTES_PER_SECOND = 6000

SILENT_FRAME = bytes.fromhex("fff364c40000000348000000004c414d45332e313030").ljust(144, b"\x00")
FRAME_SECONDS = 0.024


def silence(seconds: float) -> bytes:
    return SILENT_FRAME * max(1, int(round(seconds / FRAME_SECONDS)))


def ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def wav_to_mp3(wav: bytes) -> bytes:
    """Same MP3 format as the Edge voices (24 kHz mono, 48 kbps), so pieces can be joined byte for byte."""
    cmd = [ffmpeg_exe(), "-loglevel", "error", "-i", "pipe:0", "-map_metadata", "-1", "-ar", "24000", "-ac", "1",
           "-c:a", "libmp3lame", "-b:a", "48k", "-reservoir", "0", "-write_xing", "0", "-id3v2_version", "0",
           "-f", "mp3", "pipe:1"]
    return subprocess.run(cmd, input=wav, capture_output=True, check=True, timeout=60).stdout


def estimate_marks(text: str, seconds: float) -> list[dict[str, Any]]:
    """Gemini sends no timings, so share the time between sentences by length."""
    parts = _sentences(re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", text)).strip())
    total = sum(len(p) for p in parts) or 1
    marks, at = [], 0
    for p in parts:
        end = at + len(p)
        marks.append({"start": round(at / total * seconds * 1000), "end": round(end / total * seconds * 1000), "text": p})
        at = end
    return marks


async def _gemini_speech(text: str, voice: str, style: str) -> tuple[bytes, list[dict[str, Any]]]:
    name = gemini_name(voice)
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise VoiceError("Gemini voices need GEMINI_API_KEY in the Vercel project settings.")
    model = os.environ.get("GEMINI_TTS_MODEL", "").strip() or "gemini-3.8-flash-tts"
    part: dict[str, Any] = {"text": text}
    if style:
        part["speech_metadata"] = {"style": style}
    body = {
        "contents": [{"role": "user", "parts": [part]}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"voice": name}}},
    }
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                         headers={"x-goog-api-key": key}, json=body)
    if r.status_code != 200:
        kind = VoiceError if r.status_code in (400, 401, 403, 404) else RuntimeError
        raise kind(f"Gemini voice error {r.status_code}: {r.text[:300]}")
    for cand in r.json().get("candidates", []):
        for p in cand.get("content", {}).get("parts", []):
            data = p.get("inlineData") or p.get("inline_data")
            if data and data.get("data"):
                mp3 = await asyncio.to_thread(wav_to_mp3, base64.b64decode(data["data"]))
                return mp3, estimate_marks(text, len(mp3) / BYTES_PER_SECOND)
    raise RuntimeError("Gemini returned no audio for this part (it may have been blocked).")


async def synthesize(text: str, voice: str, rate: str = "+0%", pitch: str = "+0Hz",
                     volume: str = "+0%", style: str = "") -> tuple[bytes, list[dict[str, Any]]]:
    if is_gemini(voice):
        return await _gemini_speech(text, voice, style)
    communicate = edge_tts.Communicate(
        text, voice, rate=rate, pitch=pitch, volume=volume, boundary="SentenceBoundary"
    )
    audio = bytearray()
    marks: list[dict[str, Any]] = []
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio.extend(chunk["data"])
        elif chunk["type"] in ("SentenceBoundary", "WordBoundary"):
            marks.append({
                "start": round(chunk["offset"] / 10_000),
                "end": round((chunk["offset"] + chunk["duration"]) / 10_000),
                "text": chunk["text"],
            })
    if not audio:
        raise RuntimeError("No audio came back. Check the voice name and tone values.")
    return bytes(audio), marks


def srt_time(ms: float) -> str:
    ms = int(ms)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def build_srt(cues: list[dict[str, Any]]) -> str:
    lines = []
    for i, c in enumerate(cues, 1):
        lines += [str(i), f"{srt_time(c['start'])} --> {srt_time(c['end'])}", c["text"], ""]
    return "\n".join(lines)