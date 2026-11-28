# Roblox Soundex

Minimal-intervention audio compliance web application for Roblox audio uploads.

## Policy & Copyright Notice

Roblox Soundex enforces Roblox's technical upload requirements (`.mp3`, `.ogg`, `.wav`, `.flac`, `< 20 MB`, `< 7 minutes`, `<= 48 kHz`, channels `{1, 2, 3, 6}`) **without** altering pitch, tempo, loudness, EQ, or dynamics, and **does not** modify audio to evade copyright detection. Users must confirm they own the rights or have proper licensing before analyzing or converting audio.

## Requirements

- **Python 3.11+**
- **ffmpeg** and **ffprobe** available in `PATH`

## Setup & Run (Windows PowerShell)

```powershell
cd roblox-soundex
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open `http://127.0.0.1:8000` in your browser.

## API Endpoints

- `GET /api/health` — Checks `ffmpeg`, `ffprobe`, and `soxr` resampler availability.
- `POST /api/analyze` — Multipart upload (`file`, `ownership_confirmed`), validates magic bytes + `ffprobe`, returns metrics, per-rule pass/fail report, and conversion plan.
- `POST /api/convert` — Runs minimal-intervention `ffmpeg` conversion (or passthrough), re-probes output to verify all Roblox rules, and returns before/after metrics + preview/download URLs.
- `GET /api/preview/{job_id}` — Streams converted audio for in-browser preview.
- `GET /api/download/{job_id}` — Streams `<original>_roblox-ready.<ext>` (or `.zip` for split parts) and schedules temp directory cleanup.
