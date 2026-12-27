"""
Story Voice Studio: web API for the Edge neural voices, plus a Claude connector.

On Vercel this file is the Python function (FastAPI is detected automatically)
and public/index.html is served from the CDN. Locally, run:  python app.py
"""

from __future__ import annotations

import base64
import hmac
import os
import time
from pathlib import Path
from typing import Any

import edge_tts
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

import mcp_server
import tts_engine as eng

app = FastAPI(title="Story Voice Studio")

ACCESS_KEY = os.environ.get("ACCESS_KEY", "").strip()


@app.middleware("http")
async def check_access_key(request: Request, call_next):
    # Optional lock: set ACCESS_KEY in Vercel so strangers can't use your app.
    if ACCESS_KEY and request.url.path.startswith("/api/") and request.url.path != "/api/health" \
            and not request.url.path.startswith("/api/mcp/"):
        if request.headers.get("x-access-key", "") != ACCESS_KEY:
            return JSONResponse({"detail": "Access key needed."}, status_code=401)
    return await call_next(request)


class ToneIn(BaseModel):
    text: str = Field(min_length=1, max_length=3000)
    voice: str = Field(default=eng.DEFAULT_CAST["NARRATOR"]["voice"], max_length=80)
    rate: str = "+0%"
    pitch: str = "+0Hz"
    volume: str = "+0%"


class PlanIn(BaseModel):
    script: str = Field(max_length=400_000)
    cast: dict[str, dict[str, Any]] | None = None
    settings: dict[str, float] | None = None


_voice_cache: dict[str, Any] = {"at": 0.0, "voices": []}


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "locked": bool(ACCESS_KEY)}


@app.get("/api/config")
def config() -> dict[str, Any]:
    return {
        "cast": eng.DEFAULT_CAST,
        "moods": {k: {"rate": v[0], "pitch": v[1], "volume": v[2]} for k, v in eng.MOODS.items()},
        "settings": eng.DEFAULT_SETTINGS,
        "storyVoices": eng.STORY_VOICES,
        "maxChars": eng.MAX_CHARS,
    }


@app.get("/api/voices")
async def voices() -> dict[str, Any]:
    if not _voice_cache["voices"] or time.time() - _voice_cache["at"] > 86_400:
        try:
            all_voices = await edge_tts.list_voices()
        except Exception as e:
            return {"voices": eng.STORY_VOICES, "error": str(e)}
        _voice_cache["voices"] = sorted(
            (
                {"ShortName": v["ShortName"], "Gender": v.get("Gender", ""), "Locale": v.get("Locale", "")}
                for v in all_voices
                if str(v.get("Locale", "")).startswith("en-")
            ),
            key=lambda v: (v["Locale"], v["ShortName"]),
        )
        _voice_cache["at"] = time.time()
    return {"voices": _voice_cache["voices"]}


@app.post("/api/plan")
def plan(body: PlanIn) -> dict[str, Any]:
    jobs = eng.parse_script(body.script, body.cast, body.settings)
    speech = [j for j in jobs if j.kind == "speech"]
    return {
        "jobs": eng.jobs_as_dicts(jobs),
        "speechParts": len(speech),
        "characters": sum(len(j.text) for j in speech),
    }


def _free_voice_only(voice: str) -> None:
    # Gemini is billed to the owner, so only the secret Claude connector may use it.
    if eng.is_gemini(voice):
        raise HTTPException(status_code=403, detail="Gemini voices are only available through the Claude connector.")


@app.post("/api/tts")
async def tts(body: ToneIn) -> dict[str, Any]:
    _free_voice_only(body.voice)
    try:
        audio, marks = await eng.synthesize(body.text, body.voice, body.rate, body.pitch, body.volume)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Voice service error: {e}")
    return {
        "audio": base64.b64encode(audio).decode("ascii"),
        "seconds": round(len(audio) / eng.BYTES_PER_SECOND, 3),
        "marks": marks,
    }


@app.post("/api/preview")
async def preview(body: ToneIn) -> Response:
    _free_voice_only(body.voice)
    try:
        audio, _ = await eng.synthesize(body.text[:500], body.voice, body.rate, body.pitch, body.volume)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Voice service error: {e}")
    return Response(content=audio, media_type="audio/mpeg")


# ------------------------------------------------------------ Claude connector ---
# Add this as a custom connector in Claude:  https://<your-app>/api/mcp/<MCP_SECRET>

MCP_SECRET = os.environ.get("MCP_SECRET", "").strip()


def _mcp_ok(key: str) -> bool:
    return len(MCP_SECRET) >= 24 and hmac.compare_digest(key.encode(), MCP_SECRET.encode())


@app.post("/api/mcp/{key}")
async def mcp_post(key: str, request: Request) -> Response:
    if not _mcp_ok(key):
        return Response("Not found", status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    out = await mcp_server.handle_body(body)
    if out is None:
        return Response(status_code=202)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/mcp/{key}")
async def mcp_get(key: str) -> Response:
    if not _mcp_ok(key):
        return Response("Not found", status_code=404)
    return Response("Method Not Allowed", status_code=405, headers={"Allow": "POST"})


@app.delete("/api/mcp/{key}")
async def mcp_delete(key: str) -> Response:
    return Response(status_code=200 if _mcp_ok(key) else 404)


if not os.environ.get("VERCEL"):
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "public", html=True), name="public")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    print(f"Open http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port)