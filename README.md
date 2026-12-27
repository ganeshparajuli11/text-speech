# Story Voice Studio

Turn a script into a multi-speaker narration with downloadable MP3 audio and SRT captions. The browser editor lets you assign voices, preview delivery, adjust pacing, and mark pauses and moods. A separate Model Context Protocol (MCP) connector supports episode production with audio, scene images, thumbnails, and video.

[Open the production app](https://story-voice-studio-sigma.vercel.app/)

## Run locally

Use Python 3.12 and an internet connection for Microsoft Edge speech synthesis. The browser editor uses plain HTML, CSS, and JavaScript. There is no frontend build step.

On macOS or Linux, run these commands from a terminal.

```sh
git clone https://github.com/ganeshparajuli11/text-speech.git
cd text-speech
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

On Windows PowerShell, after cloning and entering the repository, run the following.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

Open [the editor](http://127.0.0.1:8000/) and try the built-in example. The [health endpoint](http://127.0.0.1:8000/api/health) reports whether the app is running and whether the web API requires a key. Stop the server with Ctrl+C.

## Try a short script

```text
NARRATOR: At midnight the station clock stopped.
[pause 1]
HER: [soft] Did you hear that?
HIM: [tense] The last train left an hour ago.
```

Choose voices for the narrator and both speakers, preview them, and generate the narration. The editor assembles the audio and captions in your browser. A blank line adds a paragraph pause. Lines starting with `#` are ignored.

Speech requests send text to the Edge speech service. The editor saves the script, settings, cast, and any entered access key in browser local storage. Use a trusted browser profile and clear site data on shared devices.

## Configuration

The local editor works without credentials. Set `ACCESS_KEY` before making the speech API available to other users. The app reads process environment variables at startup. It does not load `.env` automatically.

On macOS or Linux, copy the template once, edit the private file, then load it in your shell before starting the app. Only source a file you control.

```sh
cp -n .env.example .env
chmod 600 .env
# Edit .env locally, then run the following in the same shell.
set -a
. ./.env
set +a
python app.py
```

In PowerShell, set the corresponding process environment variables before launching the app. Keep secrets out of version control, screenshots, and shared logs.

| Variable | Purpose |
| --- | --- |
| `PORT` | Local HTTP port, default 8000. |
| `ACCESS_KEY` | Optional web API lock. Enter the same value in the editor. A blank value leaves the voice API unlocked. |
| `MCP_SECRET` | Separate random secret of at least 24 characters. Without it, the connector returns 404. |
| `BLOB_READ_WRITE_TOKEN`, `BLOB_STORE_ID` | Vercel Blob configuration for persistent episode state and media. Use a read/write token locally or an appropriately authenticated linked store on Vercel. |
| `CF_API_TOKEN`, `CF_ACCOUNT_ID`, `CF_IMAGE_MODEL` | Optional Cloudflare image generation. If no account ID is supplied, the app attempts account discovery. |
| `GEMINI_API_KEY`, `GEMINI_IMAGE_MODEL` | Optional Gemini image generation when no Cloudflare token is set. |
| `GEMINI_API_KEY`, `GEMINI_TTS_MODEL` | Optional paid Gemini voices (`gemini:Sulafat`) in the connector. The web API refuses them so visitors cannot spend your credit. |

Model defaults are in `.env.example`. You can provide image URLs instead of configuring an image generator. Leave `VERCEL` unset locally so FastAPI serves the editor.

## API and episode tools

| Method and path | Result |
| --- | --- |
| `GET /api/health` | Availability and lock status |
| `GET /api/config` | Default cast, moods, settings and chunk size |
| `GET /api/voices` | English voices with a built-in fallback list |
| `POST /api/plan` | Speech and pause jobs for a marked-up script |
| `POST /api/preview` | MP3 preview of the first 500 characters |
| `POST /api/tts` | Base64 MP3 audio, duration and timing marks |
| `POST /api/mcp/{key}` | JSON-RPC connector for voice and episode tools |

When the web API is locked, send the `x-access-key` header for voice and planning requests. Health is public. The connector uses its own secret in the URL. Treat that full URL as a password.

For a quick local check without synthesizing audio, use the unlocked local server.

```sh
curl -fsS http://127.0.0.1:8000/api/health
curl -fsS http://127.0.0.1:8000/api/plan \
  -H 'Content-Type: application/json' \
  -d '{"script":"NARRATOR: A door opened."}'
```

Episode tools save progress between calls. Repeat audio generation and video rendering until each reports completion. Rendering uses FFmpeg via `imageio-ffmpeg` or a system `ffmpeg` executable.

**Storage privacy** — The deployed implementation writes episode state and media to Vercel Blob with public access. Anyone with an object URL can read that object. The editor key and MCP secret do not protect those URLs. Avoid storing confidential scripts or media there.

## Deploy on Vercel

Import the repository using the repository root. Keep Python 3.12, install from `requirements.txt`, and leave the frontend build command unset. Configure the relevant environment variables privately in the Vercel project. Connect Blob if you need episode storage. Deploy, then check `/` and `/api/health` before generating audio.

The production source snapshot comes from Vercel deployment `92ifBCybePeJ987SoyYzGBQJTMvP`. The repository contains the application files, dependency declarations and deployment configuration. Account settings, live secrets, and stored episodes are external to the source.

| File | Responsibility |
| --- | --- |
| `public/index.html` | Browser interface, script editor, audio assembly and downloads |
| `app.py` | FastAPI application, access control, API routes and local entry point |
| `tts_engine.py` | Parsing, voice selection, tone, synthesis, timing and captions |
| `mcp_server.py` | MCP message handling and tool definitions |
| `episodes.py` | Episode storage, image processing, audio and video production |
| `requirements.txt`, `.python-version`, `vercel.json` | Python packages, interpreter version and 300-second function duration setting |
