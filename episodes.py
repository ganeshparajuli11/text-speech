"""
Episode pipeline for the Claude connector: script -> voice -> images -> video.
Stored in a Vercel Blob store; long jobs are split into steps that each fit in
one function call, and Claude calls the same tool again until it reports done.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import httpx

import tts_engine as eng

PREFIX = "episodes/"
ACCESS = "public"
W, H, FPS = 1280, 720, 15


def _blob():
    from vercel import blob

    return blob


def storage_ready() -> bool:
    return bool(os.environ.get("BLOB_READ_WRITE_TOKEN") or os.environ.get("BLOB_STORE_ID"))


async def put(path: str, data: bytes, content_type: str) -> str:
    blob = _blob()
    if len(data) > 90 * 1024 * 1024:
        part = 32 * 1024 * 1024
        async with blob.multipart_upload_blob(path, access=ACCESS, content_type=content_type,
                                              allow_overwrite=True) as up:
            for i in range(0, len(data), part):
                chunk = data[i: i + part]
                await up.upload_part(chunk, content_length=len(chunk))
        return up.result.url
    res = await blob.put_blob(path, data, access=ACCESS, content_type=content_type,
                              allow_overwrite=True, cache_control_max_age=60)
    return res.url


async def get(url_or_path: str) -> bytes:
    res = await _blob().get_blob(url_or_path, access=ACCESS)
    return res.body


async def delete(urls: list[str]) -> None:
    if urls:
        await _blob().delete_blob(urls)


async def list_paths(prefix: str) -> list[Any]:
    out = []
    async for item in _blob().query_blobs(prefix=prefix):
        out.append(item)
    return out


async def _latest_state(ep_id: str) -> Any | None:
    items = [it for it in await list_paths(f"{PREFIX}{ep_id}/state-") if it.pathname.endswith(".json")]
    return max(items, key=lambda it: it.pathname) if items else None


async def load(ep_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z0-9-]{4,60}", ep_id or ""):
        raise ValueError("Unknown episode id.")
    latest = await _latest_state(ep_id)
    if not latest:
        raise ValueError(f"Episode {ep_id} not found.")
    ep = json.loads(await get(latest.url))
    ep["_state_url"] = latest.url
    return ep


async def save(ep: dict[str, Any]) -> None:
    ep["updated"] = int(time.time())
    old = ep.pop("_state_url", None)
    path = f"{PREFIX}{ep['id']}/state-{time.time_ns():020d}.json"
    ep["_state_url"] = await put(path, json.dumps({k: v for k, v in ep.items() if k != "_state_url"}).encode(),
                                 "application/json")
    if old:
        try:
            await delete([old])
        except Exception:
            pass


def summary(ep: dict[str, Any]) -> dict[str, Any]:
    a, v = ep["audio"], ep["video"]
    speech = sum(1 for j in ep["jobs"] if j["kind"] == "speech")
    done_speech = sum(1 for j in ep["jobs"][: a["next"]] if j["kind"] == "speech")
    return {
        "id": ep["id"],
        "title": ep["title"],
        "audio": "done" if a.get("url") else f"{done_speech}/{speech} parts",
        "audio_minutes": round(a.get("seconds", 0) / 60, 1) if a.get("url") else None,
        "audio_url": a.get("url"),
        "captions_url": a.get("srt_url"),
        "scene_images": len(ep["images"]),
        "thumbnail_url": ep.get("thumbnail"),
        "video": "done" if v.get("url") else (f"{v.get('rendered', 0)}/{len(v.get('pieces', []))} pieces" if v.get("pieces") else "not started"),
        "video_url": v.get("url"),
        "video_mb": v.get("mb"),
        "next_step": next_step(ep),
    }


def next_step(ep: dict[str, Any]) -> str:
    if not ep["audio"].get("url"):
        return "Call generate_audio again until audio is done."
    if not ep["images"]:
        return "Add scene images with add_images (6 to 10 is best)."
    if not ep.get("thumbnail"):
        return "Make the YouTube thumbnail with make_thumbnail (optional), then render_video."
    if not ep["video"].get("url"):
        return "Call render_video until the video is done."
    return "Finished. Share the links, upload to YouTube, then delete_episode to free storage."


async def create_episode(title: str, script: str, cast: dict | None = None,
                         settings: dict | None = None) -> dict[str, Any]:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "episode"
    ep_id = f"{slug}-{secrets.token_hex(3)}"
    merged_cast = {k: dict(v) for k, v in eng.DEFAULT_CAST.items()}
    for k, v in (cast or {}).items():
        merged_cast.setdefault(k.upper(), dict(eng.DEFAULT_CAST["NARRATOR"])).update(v)
    jobs = eng.jobs_as_dicts(eng.parse_script(script, merged_cast, settings))
    for voice in {j["voice"] for j in jobs if j["kind"] == "speech" and eng.is_gemini(j["voice"])}:
        eng.gemini_name(voice)
        if not os.environ.get("GEMINI_API_KEY", "").strip():
            raise ValueError("Gemini voices need GEMINI_API_KEY in the Vercel project settings.")
    if not any(j["kind"] == "speech" for j in jobs):
        raise ValueError("The script has nothing to read.")
    ep = {
        "id": ep_id, "title": title, "created": int(time.time()),
        "cast": merged_cast, "settings": settings or {},
        "jobs": jobs,
        "audio": {"next": 0, "pieces": []},
        "images": [], "thumbnail": None,
        "video": {},
    }
    await put(f"{PREFIX}{ep_id}/script.txt", script.encode(), "text/plain; charset=utf-8")
    await save(ep)
    chars = sum(len(j["text"]) for j in jobs)
    return {**summary(ep), "characters": chars, "estimated_minutes": round(chars / 850 + sum(j["seconds"] for j in jobs) / 60, 1)}


async def _synth_retry(job: dict[str, Any]) -> tuple[bytes, list]:
    for attempt in range(4):
        try:
            return await eng.synthesize(job["text"], job["voice"], job["rate"], job["pitch"], job["volume"],
                                        job.get("style", ""))
        except eng.VoiceError:
            raise
        except Exception:
            if attempt == 3:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")


async def generate_audio(ep_id: str, budget: float = 50, workers: int = 8) -> dict[str, Any]:
    ep = await load(ep_id)
    a = ep["audio"]
    if a.get("url"):
        return summary(ep)
    jobs = ep["jobs"]
    start = a["next"]
    t0 = time.time()
    results: dict[int, tuple[bytes, list]] = {}
    # Gemini is slower and rate limited, so take smaller bites.
    size = workers * 2
    if any(j["kind"] == "speech" and eng.is_gemini(j["voice"]) for j in jobs):
        size, budget = 6, min(budget, 25)
    failed: Exception | None = None
    i = start
    while i < len(jobs) and not failed and time.time() - t0 < budget:
        batch = []
        j = i
        while j < len(jobs) and len(batch) < size:
            if jobs[j]["kind"] == "speech":
                batch.append(j)
            j += 1
        outs = await asyncio.gather(*(_synth_retry(jobs[k]) for k in batch), return_exceptions=True)
        for k, o in zip(batch, outs):
            if isinstance(o, BaseException):
                failed, j = o, k  # keep the finished parts before this one
                break
            results[k] = o
        i = j
    end = i
    if failed and not results:
        raise failed
    if end > start:
        audio = bytearray()
        cues = []
        for k in range(start, end):
            job = jobs[k]
            if job["kind"] == "pause":
                audio += eng.silence(job["seconds"])
                continue
            mp3, marks = results[k]
            t_ms = len(audio) / eng.BYTES_PER_SECOND * 1000
            cues += [{"start": t_ms + m["start"], "end": t_ms + m["end"], "text": m["text"]} for m in marks]
            audio += mp3
        n = len(a["pieces"])
        url = await put(f"{PREFIX}{ep_id}/audio-part-{n:03}.mp3", bytes(audio), "audio/mpeg")
        a["pieces"].append({"url": url, "seconds": len(audio) / eng.BYTES_PER_SECOND, "cues": cues})
        a["next"] = end

    if a["next"] >= len(jobs):
        full = bytearray()
        cues = []
        for p in a["pieces"]:
            offset = len(full) / eng.BYTES_PER_SECOND * 1000
            cues += [{"start": c["start"] + offset, "end": c["end"] + offset, "text": c["text"]} for c in p["cues"]]
            full += await get(p["url"])
        a["url"] = await put(f"{PREFIX}{ep_id}/audio.mp3", bytes(full), "audio/mpeg")
        a["srt_url"] = await put(f"{PREFIX}{ep_id}/captions.srt", eng.build_srt(cues).encode(), "text/plain; charset=utf-8")
        a["seconds"] = len(full) / eng.BYTES_PER_SECOND
        await delete([p["url"] for p in a["pieces"]])
        a["pieces"] = []
    await save(ep)
    if failed:
        return {**summary(ep), "note": f"Stopped early, finished parts are saved: {failed}"}
    return summary(ep)


def _cover(img, w: int, h: int):
    from PIL import Image

    img = img.convert("RGB")
    scale = max(w / img.width, h / img.height)
    img = img.resize((max(w, round(img.width * scale)), max(h, round(img.height * scale))), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


async def _fetch_image(url: str) -> bytes:
    async with httpx.AsyncClient(follow_redirects=True, timeout=40) as c:
        r = await c.get(url)
        r.raise_for_status()
        if len(r.content) > 25 * 1024 * 1024:
            raise ValueError("Image is larger than 25 MB.")
        return r.content


async def _gemini_image(prompt: str) -> bytes:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise ValueError("No image service is set up in Vercel (CF_API_TOKEN or GEMINI_API_KEY). Pass image URLs instead.")
    model = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9"}},
    }
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                         headers={"x-goog-api-key": key}, json=body)
    if r.status_code != 200:
        raise ValueError(f"Gemini error {r.status_code}: {r.text[:300]}")
    for cand in r.json().get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            data = part.get("inlineData") or part.get("inline_data")
            if data and data.get("data"):
                return base64.b64decode(data["data"])
    raise ValueError("Gemini returned no image (the prompt may have been blocked).")


async def _cloudflare_image(prompt: str) -> bytes:
    acct = os.environ.get("CF_ACCOUNT_ID", "").strip()
    token = os.environ.get("CF_API_TOKEN", "").strip()
    model = os.environ.get("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b")
    files = {"prompt": (None, prompt), "width": (None, "1344"), "height": (None, "768")}
    async with httpx.AsyncClient(timeout=120) as c:
        if not acct:
            a = await c.get("https://api.cloudflare.com/client/v4/accounts", headers={"Authorization": f"Bearer {token}"})
            accts = (a.json().get("result") or []) if a.status_code == 200 else []
            if not accts:
                raise ValueError(f"Set CF_ACCOUNT_ID in Vercel (could not look it up: {a.status_code} {a.text[:200]})")
            acct = accts[0]["id"]
        r = await c.post(f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}",
                         headers={"Authorization": f"Bearer {token}"}, files=files)
    if r.status_code != 200:
        raise ValueError(f"Cloudflare error {r.status_code}: {r.text[:300]}")
    if r.headers.get("content-type", "").startswith("image/"):
        return r.content
    res = r.json().get("result") or {}
    img = res.get("image") if isinstance(res, dict) else None
    if not img:
        raise ValueError(f"Cloudflare returned no image: {r.text[:200]}")
    return base64.b64decode(img)


async def _image_bytes(item: dict[str, Any]) -> bytes:
    if item.get("url"):
        return await _fetch_image(item["url"])
    if item.get("prompt"):
        if os.environ.get("CF_API_TOKEN"):
            return await _cloudflare_image(item["prompt"])
        return await _gemini_image(item["prompt"])
    raise ValueError("Each image needs a url or a prompt.")


def _to_jpeg(raw: bytes, w: int, h: int) -> bytes:
    from PIL import Image

    img = _cover(Image.open(io.BytesIO(raw)), w, h)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return out.getvalue()


async def add_images(ep_id: str, images: list[dict[str, Any]], replace: bool = False) -> dict[str, Any]:
    ep = await load(ep_id)
    if replace:
        await delete([im["url"] for im in ep["images"]])
        ep["images"] = []
    errors = []
    for item in images[:20]:
        try:
            jpg = _to_jpeg(await _image_bytes(item), 1920, 1080)
            n = len(ep["images"])
            url = await put(f"{PREFIX}{ep_id}/scene-{n:02}-{secrets.token_hex(2)}.jpg", jpg, "image/jpeg")
            ep["images"].append({"url": url, "caption": item.get("caption", "")})
        except Exception as e:
            errors.append(f"{item.get('url') or item.get('prompt', '')[:60]}: {e}")
    ep["video"] = {}
    await save(ep)
    return {**summary(ep), "images": [im["url"] for im in ep["images"]], "errors": errors}


FONT_URL = "https://raw.githubusercontent.com/google/fonts/main/ofl/anton/Anton-Regular.ttf"


def _font(size: int):
    from PIL import ImageFont

    local = Path(__file__).parent / "fonts" / "Anton-Regular.ttf"
    cached = Path(tempfile.gettempdir()) / "Anton-Regular.ttf"
    if not local.exists() and not cached.exists():
        try:
            cached.write_bytes(httpx.get(FONT_URL, timeout=20, follow_redirects=True).content)
        except Exception:
            pass
    for p in (local, cached, Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")):
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                continue
    return ImageFont.load_default(size=size)


def render_thumbnail(raw: bytes, text: str) -> bytes:
    from PIL import Image, ImageDraw

    img = _cover(Image.open(io.BytesIO(raw)), 1280, 720)
    shade = Image.new("L", (1, 720))
    for y in range(720):
        shade.putpixel((0, y), int(max(0, (y - 300) / 420) * 200))
    img.paste(Image.new("RGB", (1280, 720), (0, 0, 0)), (0, 0), shade.resize((1280, 720)))
    draw = ImageDraw.Draw(img)
    text = text.strip().upper()
    size = 110
    while size > 44:
        font = _font(size)
        lines = textwrap.wrap(text, width=max(8, int(1180 / (size * 0.45))))
        heights = [draw.textbbox((0, 0), ln, font=font, stroke_width=6)[3] for ln in lines]
        widest = max(draw.textbbox((0, 0), ln, font=font, stroke_width=6)[2] for ln in lines)
        if len(lines) <= 3 and widest <= 1200 and sum(heights) + 12 * len(lines) < 330:
            break
        size -= 8
    y = 700 - sum(heights) - 12 * len(lines)
    for ln, hgt in zip(lines, heights):
        w = draw.textbbox((0, 0), ln, font=font, stroke_width=6)[2]
        fill = (255, 214, 64) if ln is lines[-1] and len(lines) > 1 else (255, 255, 255)
        draw.text(((1280 - w) / 2, y), ln, font=font, fill=fill, stroke_width=6, stroke_fill=(0, 0, 0))
        y += hgt + 12
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


async def make_thumbnail(ep_id: str, text: str, image_url: str | None = None,
                         prompt: str | None = None, scene: int | None = None) -> dict[str, Any]:
    ep = await load(ep_id)
    if image_url or prompt:
        raw = await _image_bytes({"url": image_url, "prompt": prompt})
    elif ep["images"]:
        raw = await get(ep["images"][scene or 0]["url"])
    else:
        raise ValueError("Give an image_url or prompt, or add scene images first.")
    jpg = render_thumbnail(raw, text)
    ep["thumbnail"] = await put(f"{PREFIX}{ep_id}/thumbnail-{secrets.token_hex(2)}.jpg", jpg, "image/jpeg")
    await save(ep)
    return summary(ep)


ffmpeg_exe = eng.ffmpeg_exe


MAX_UPLOAD_MB = 95


def video_kbps(seconds: float) -> int:
    budget = MAX_UPLOAD_MB * 8_000 / max(seconds, 1) - 48 - 12
    return int(max(150, min(700, budget)))


MAX_PIECE = 150.0


def plan_video(seconds: float, n_images: int) -> list[dict[str, Any]]:
    pieces = []
    scene_len = seconds / n_images
    for s in range(n_images):
        s_start = s * scene_len
        t = 0.0
        while t < scene_len - 0.01:
            d = min(MAX_PIECE, scene_len - t)
            pieces.append({"scene": s, "offset": round(t, 3), "scene_len": round(scene_len, 3),
                           "seconds": round(d, 3), "start": round(s_start + t, 3)})
            t += d
    return pieces


def render_piece(img_path: str, piece: dict[str, Any], out: str, kbps: int = 700) -> None:
    s = piece["scene"]
    L = piece["scene_len"]
    off = piece["offset"]
    bw, bh = 1440, 810
    p = f"((t+{off})/{L})"
    moves = [
        (f"(in_w-out_w)*{p}", "(in_h-out_h)/2"),
        (f"(in_w-out_w)*(1-{p})", "(in_h-out_h)*0.3"),
        ("(in_w-out_w)/2", f"(in_h-out_h)*(1-{p})"),
        (f"(in_w-out_w)*{p}", f"(in_h-out_h)*{p}"),
    ]
    x, y = moves[s % len(moves)]
    vf = f"scale={bw}:{bh},crop={W}:{H}:x='{x}':y='{y}',format=yuv420p"
    cmd = [ffmpeg_exe(), "-loglevel", "error", "-y", "-loop", "1", "-framerate", str(FPS), "-i", img_path,
           "-vf", vf, "-t", f"{piece['seconds']:.3f}", "-r", str(FPS),
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "30",
           "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k", "-g", str(FPS * 10), "-an", out]
    subprocess.run(cmd, check=True, timeout=280)


async def render_video(ep_id: str, budget: float = 50) -> dict[str, Any]:
    ep = await load(ep_id)
    a, v = ep["audio"], ep["video"]
    if not a.get("url"):
        raise ValueError("Make the audio first (generate_audio).")
    if not ep["images"]:
        raise ValueError("Add at least one scene image first (add_images).")
    if v.get("url"):
        return summary(ep)
    if not v.get("pieces"):
        v.update({"pieces": plan_video(a["seconds"], len(ep["images"])), "rendered": 0, "urls": []})
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        img_cache: dict[int, str] = {}
        while v["rendered"] < len(v["pieces"]) and time.time() - t0 < budget:
            piece = v["pieces"][v["rendered"]]
            s = piece["scene"]
            if s not in img_cache:
                path = os.path.join(tmp, f"scene{s}.jpg")
                Path(path).write_bytes(await get(ep["images"][s]["url"]))
                img_cache[s] = path
            out = os.path.join(tmp, f"piece{v['rendered']}.mp4")
            await asyncio.to_thread(render_piece, img_cache[s], piece, out, video_kbps(a["seconds"]))
            url = await put(f"{PREFIX}{ep_id}/video-part-{v['rendered']:03}.mp4", Path(out).read_bytes(), "video/mp4")
            os.remove(out)
            v["urls"].append(url)
            v["rendered"] += 1
            await save(ep)
            if v["rendered"] < len(v["pieces"]) and time.time() - t0 > budget * 0.6:
                break

        if v["rendered"] >= len(v["pieces"]):
            if time.time() - t0 > budget * 0.5:
                await save(ep)
                return {**summary(ep), "note": "All pieces rendered. Call render_video once more to join them."}
            lst = os.path.join(tmp, "list.txt")
            Path(lst).write_text("\n".join(f"file '{u}'" for u in v["urls"]))
            final = os.path.join(tmp, "video.mp4")
            cmd = [ffmpeg_exe(), "-loglevel", "error", "-y",
                   "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                   "-f", "concat", "-safe", "0", "-i", lst, "-i", a["url"],
                   "-map", "0:v", "-map", "1:a", "-c", "copy", "-shortest", "-movflags", "+faststart", final]
            await asyncio.to_thread(subprocess.run, cmd, check=True, timeout=240)
            data = Path(final).read_bytes()
            v["url"] = await put(f"{PREFIX}{ep_id}/video-{secrets.token_hex(3)}.mp4", data, "video/mp4")
            v["mb"] = round(len(data) / 1e6, 1)
            await delete(v["urls"])
            v["urls"] = []
            await save(ep)
    return summary(ep)


async def list_episodes() -> list[dict[str, Any]]:
    items = await list_paths(PREFIX)
    eps = []
    latest: dict[str, Any] = {}
    for it in items:
        if re.search(r"/state-\d+\.json$", it.pathname):
            latest[it.pathname.split("/")[1]] = max(latest.get(it.pathname.split("/")[1], it), it, key=lambda x: x.pathname)
    for it in latest.values():
        try:
            eps.append(summary(json.loads(await get(it.url))))
        except Exception:
            continue
    used = sum(getattr(it, "size", 0) or 0 for it in items)
    return [{"storage_used_mb": round(used / 1e6, 1), "storage_free_limit_mb": 1000}] + eps


async def delete_episode(ep_id: str, keep_audio: bool = False) -> dict[str, Any]:
    await load(ep_id)
    items = await list_paths(f"{PREFIX}{ep_id}/")
    gone = [it.url for it in items if not (keep_audio and re.search(r"/(audio\.mp3|captions\.srt|state-\d+\.json|script\.txt)$", it.pathname))]
    await delete(gone)
    return {"deleted_files": len(gone)}