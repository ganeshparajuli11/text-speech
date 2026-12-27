"""
Claude connector (MCP over HTTP, JSON responses only).

Connector URL:  https://<your-app>/api/mcp/<MCP_SECRET>
The secret in the URL is the password; a wrong secret gets a plain 404.
"""

from __future__ import annotations

import json
import os
from typing import Any

import episodes as epi
import tts_engine as eng

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

INSTRUCTIONS = """Story Voice Studio makes long-form narrated story videos for YouTube (romance / love-story channel).
Workflow for a full episode:
1. Write or edit the story yourself in the script markup (see script_guide), then create_episode.
2. Call generate_audio repeatedly until audio is "done" (each call does ~50 s of work).
3. Get 6-10 scene images: pass image URLs (e.g. from OpenArt) or prompts (prompts need a paid Gemini key) to add_images.
   Keep one consistent art style and the same characters across scenes. 16:9 works best.
4. make_thumbnail with a short, punchy title (3-7 words).
5. Call render_video repeatedly until video is "done".
6. Give the user the video, thumbnail and captions links, plus a YouTube title, description and tags you write.
   If a YouTube upload tool is available, offer to upload. Afterwards suggest delete_episode: free storage is only 1 GB.
Never invent links: only use URLs returned by these tools."""

SCRIPT_GUIDE = """SCRIPT MARKUP
- NARRATOR: / HIM: / HER: at the start of a line switches the speaker (Andrew / Brian / Ava by default).
  Other characters' lines are read by the narrator inside the narration.
- Mood tag for the rest of that paragraph: [calm] [soft] [romantic] [sad] [whisper] [serious] [tense] [happy] [excited] [angry] [normal]
- [pause] = 0.8 s silence, [pause 2] = 2 s. A blank line = paragraph pause.
- Lines starting with # are notes and are not read.
TIPS FOR NATURAL AUDIO
- Short sentences. Contractions. Spell numbers as words when spoken ("thirty-seven dollars").
- Open with a hook, then "Let me take you back..." style flashback works well for this channel.
- About 850 characters (150 words) = 1 minute. 45 minutes is about 6,500 words.
- Put each spoken line of HIM/HER on its own line, with a mood tag where the feeling changes.
- GEMINI VOICES (more human, paid per use): in create_episode set cast voices such as "gemini:Sulafat" and add a
  "style" sentence per speaker, e.g. "Quiet, hurt, natural British accent, confiding in a close friend".
  Mood tags become acting directions; rate/pitch/volume are ignored. <sigh>, <gasp> and <laugh> work, use rarely.
  Caption timing is estimated. Always set NARRATOR, HIM and HER so free and paid voices are not mixed.
- End with a question for comments and an invitation to the next story."""


def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "script_guide",
        "description": "How to write a script for these voices (speaker labels, mood tags, pauses) plus tips for natural narration. Read before writing a story.",
        "inputSchema": _schema({}),
        "annotations": {"title": "Script guide", "readOnlyHint": True},
    },
    {
        "name": "list_voices",
        "description": "The recommended story voices (male and female) and the default cast. Any Edge neural voice name works. Also lists the paid Gemini voices and whether they are set up.",
        "inputSchema": _schema({}),
        "annotations": {"title": "Voices", "readOnlyHint": True},
    },
    {
        "name": "create_episode",
        "description": "Start an episode from a full marked-up script. Returns the episode id and an estimate of its length. Optionally change voices or tone per speaker.",
        "inputSchema": _schema({
            "title": {"type": "string", "description": "Episode title"},
            "script": {"type": "string", "description": "The whole story in script markup"},
            "cast": {"type": "object", "description": 'Optional, e.g. {"HER": {"voice": "en-US-EmmaMultilingualNeural", "rate": -5, "pitch": 0, "volume": 0}}. rate/volume in %, pitch in Hz. Gemini: {"HER": {"voice": "gemini:Sulafat", "style": "quiet, hurt, British accent"}}.'},
            "settings": {"type": "object", "description": 'Optional pauses in seconds: {"paragraph_pause": 0.7, "speaker_pause": 0.35, "default_pause": 0.8}'},
        }, ["title", "script"]),
        "annotations": {"title": "Create episode"},
    },
    {
        "name": "generate_audio",
        "description": "Make the voiceover. Each call works for about 50 seconds; call again until audio is 'done'. Then returns the MP3 and SRT captions links.",
        "inputSchema": _schema({"episode_id": {"type": "string"}}, ["episode_id"]),
        "annotations": {"title": "Generate audio"},
    },
    {
        "name": "add_images",
        "description": "Add scene images in story order (6-10 recommended). Each item has a 'url' (any public image, e.g. from OpenArt) or a 'prompt' (needs GEMINI_API_KEY, which is paid per image). Images are cropped to 16:9.",
        "inputSchema": _schema({
            "episode_id": {"type": "string"},
            "images": {"type": "array", "items": {"type": "object", "properties": {
                "url": {"type": "string"}, "prompt": {"type": "string"}, "caption": {"type": "string"}}}},
            "replace": {"type": "boolean", "description": "Remove existing scene images first"},
        }, ["episode_id", "images"]),
        "annotations": {"title": "Add scene images"},
    },
    {
        "name": "make_thumbnail",
        "description": "Make a 1280x720 YouTube thumbnail with big bold text. Uses image_url, or a Gemini prompt, or one of the episode's scene images (scene index, default 0).",
        "inputSchema": _schema({
            "episode_id": {"type": "string"},
            "text": {"type": "string", "description": "3-7 punchy words, e.g. 'HE WAS THE CRITIC ALL ALONG'"},
            "image_url": {"type": "string"}, "prompt": {"type": "string"}, "scene": {"type": "integer"},
        }, ["episode_id", "text"]),
        "annotations": {"title": "Make thumbnail"},
    },
    {
        "name": "render_video",
        "description": "Build the 720p video: each scene image gets a slow camera move, timed across the audio. Each call works for about 50 seconds; call again until video is 'done'.",
        "inputSchema": _schema({"episode_id": {"type": "string"}}, ["episode_id"]),
        "annotations": {"title": "Render video"},
    },
    {
        "name": "get_episode",
        "description": "Status and links for one episode.",
        "inputSchema": _schema({"episode_id": {"type": "string"}}, ["episode_id"]),
        "annotations": {"title": "Episode status", "readOnlyHint": True},
    },
    {
        "name": "list_episodes",
        "description": "All episodes with status, plus storage used (free limit 1 GB).",
        "inputSchema": _schema({}),
        "annotations": {"title": "List episodes", "readOnlyHint": True},
    },
    {
        "name": "delete_episode",
        "description": "Delete an episode's files to free storage (do this after uploading to YouTube). keep_audio keeps the MP3, captions and script.",
        "inputSchema": _schema({"episode_id": {"type": "string"}, "keep_audio": {"type": "boolean"}}, ["episode_id"]),
        "annotations": {"title": "Delete episode", "destructiveHint": True},
    },
]


def _need_storage() -> None:
    if not epi.storage_ready():
        raise ValueError("File storage is not connected yet (Vercel Blob). Ask the owner to connect a Blob store to the project.")


async def _call(name: str, a: dict[str, Any]) -> Any:
    if name == "script_guide":
        return SCRIPT_GUIDE
    if name == "list_voices":
        return {"story_voices": eng.STORY_VOICES, "default_cast": eng.DEFAULT_CAST, "moods": list(eng.MOODS),
                "gemini_voices": {eng.GEMINI_PREFIX + k: v for k, v in eng.GEMINI_VOICES.items()},
                "gemini_ready": bool(os.environ.get("GEMINI_API_KEY", "").strip())}
    _need_storage()
    if name == "create_episode":
        return await epi.create_episode(a["title"], a["script"], a.get("cast"), a.get("settings"))
    if name == "generate_audio":
        return await epi.generate_audio(a["episode_id"])
    if name == "add_images":
        return await epi.add_images(a["episode_id"], a.get("images") or [], bool(a.get("replace")))
    if name == "make_thumbnail":
        return await epi.make_thumbnail(a["episode_id"], a["text"], a.get("image_url"), a.get("prompt"), a.get("scene"))
    if name == "render_video":
        return await epi.render_video(a["episode_id"])
    if name == "get_episode":
        return epi.summary(await epi.load(a["episode_id"]))
    if name == "list_episodes":
        return await epi.list_episodes()
    if name == "delete_episode":
        return await epi.delete_episode(a["episode_id"], bool(a.get("keep_audio")))
    raise KeyError(name)


def _result(id_: Any, r: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": r}


def _error(id_: Any, code: int, msg: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": msg}}


async def handle_message(msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _error(None, -32600, "Invalid Request")
    if msg.get("id") is None:
        return None
    id_, m, params = msg["id"], msg["method"], msg.get("params") or {}
    if m == "initialize":
        req = str(params.get("protocolVersion", ""))
        return _result(id_, {
            "protocolVersion": req if req in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "story-voice-studio", "title": "Story Voice Studio", "version": "1.0.0"},
            "instructions": INSTRUCTIONS,
        })
    if m == "ping":
        return _result(id_, {})
    if m == "tools/list":
        return _result(id_, {"tools": TOOLS})
    if m == "tools/call":
        name = params.get("name")
        if not any(t["name"] == name for t in TOOLS):
            return _error(id_, -32602, f"Unknown tool: {name}")
        try:
            out = await _call(name, params.get("arguments") or {})
            text = out if isinstance(out, str) else json.dumps(out, indent=2)
            return _result(id_, {"content": [{"type": "text", "text": text}]})
        except Exception as e:
            return _result(id_, {"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
    if m == "resources/list":
        return _result(id_, {"resources": []})
    if m == "prompts/list":
        return _result(id_, {"prompts": []})
    return _error(id_, -32601, f"Method not found: {m}")


async def handle_body(body: Any) -> Any:
    if isinstance(body, list):
        outs = [o for o in [await handle_message(b) for b in body] if o]
        return outs or None
    return await handle_message(body)