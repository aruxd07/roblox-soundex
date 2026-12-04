"""FastAPI application for Roblox Soundex."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

from app.audio import build_plan, check_binaries, convert_job, evaluate_rules, probe_audio
from app.config import (
    ALLOWED_ORIGINS,
    CLEANUP_INTERVAL_SECONDS,
    JOB_TTL_SECONDS,
    MAX_UPLOAD_BYTES,
    TEMP_ROOT,
)
from app.models import AnalyzeResponse, ConvertRequest, ConvertResponse, HealthResponse
from app.security import (
    InMemoryRateLimiter,
    check_audio_magic_bytes,
    get_job_dir,
    sanitize_filename,
    stream_upload_to_disk,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
rate_limiter = InMemoryRateLimiter()


def _cleanup_expired_jobs() -> None:
    """Remove any job directory older than JOB_TTL_SECONDS."""
    if not TEMP_ROOT.exists():
        return
    now = time.time()
    for entry in TEMP_ROOT.iterdir():
        if not entry.is_dir():
            continue
        try:
            mtime = entry.stat().st_mtime
            if now - mtime > JOB_TTL_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        await run_in_threadpool(_cleanup_expired_jobs)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="Roblox Soundex",
    description="Minimal-intervention audio compliance tool for Roblox audio uploads.",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Max-Upload-Bytes"] = str(MAX_UPLOAD_BYTES)
    return response


def _delete_dir_sync(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _load_job_meta(job_dir: Path) -> dict:
    meta_path = job_dir / "meta.json"
    if not job_dir.exists() or not meta_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found or already expired.",
        )
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to read job metadata.",
        ) from exc


def _find_primary_output(job_dir: Path) -> Path:
    out_dir = job_dir / "output"
    if not out_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No converted output found for this job. Run /api/convert first.",
        )
    zips = list(out_dir.glob("*_roblox-ready_parts.zip"))
    if zips:
        return zips[0]
    files = [p for p in out_dir.iterdir() if p.is_file()]
    if not files:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Converted output file is missing.",
        )
    return files[0]


def _find_part_output(job_dir: Path, part_index: int) -> Path:
    if part_index < 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid part index.")
    out_dir = job_dir / "output"
    if not out_dir.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No converted output found.")
    matches = [p for p in out_dir.glob(f"*_roblox-ready_part{part_index}.*") if p.is_file()]
    if not matches:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Part {part_index} not found.")
    return matches[0]


@app.get("/", response_class=HTMLResponse)
async def serve_frontend() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Frontend not found.")
    return FileResponse(index_path, media_type="text/html; charset=utf-8")


@app.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    bins = check_binaries()
    all_ok = bins["ffmpeg_available"] and bins["ffprobe_available"]
    return HealthResponse(
        status="ok" if all_ok else "degraded",
        ffmpeg_available=bins["ffmpeg_available"],
        ffprobe_available=bins["ffprobe_available"],
        soxr_available=bins["soxr_available"],
    )


@app.post("/api/analyze", response_model=AnalyzeResponse, dependencies=[Depends(rate_limiter.check)])
async def analyze_audio(
    file: UploadFile = File(...),
    ownership_confirmed: bool = Form(False),
) -> AnalyzeResponse:
    if not ownership_confirmed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must confirm that you own the rights or have proper licensing for this audio.",
        )

    orig_stem, orig_ext = sanitize_filename(file.filename)
    job_id = str(uuid.uuid4())
    job_dir = get_job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    input_path = job_dir / f"input{orig_ext}"

    try:
        await stream_upload_to_disk(file, input_path)

        if not check_audio_magic_bytes(input_path):
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="File header does not match a supported audio format.",
            )

        metrics, notices = await run_in_threadpool(
            probe_audio, input_path, f"{orig_stem}{orig_ext}"
        )
        rules = evaluate_rules(metrics, orig_ext)
        needs_conversion, requires_duration_choice, planned_actions = build_plan(metrics, orig_ext)

        meta = {
            "job_id": job_id,
            "orig_stem": orig_stem,
            "orig_ext": orig_ext,
            "input_filename": input_path.name,
            "created_at": time.time(),
        }
        (job_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

        return AnalyzeResponse(
            job_id=job_id,
            metrics=metrics,
            rules=rules,
            needs_conversion=needs_conversion,
            requires_duration_choice=requires_duration_choice,
            planned_actions=planned_actions,
            notices=notices,
        )
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    finally:
        await file.close()


@app.post("/api/convert", response_model=ConvertResponse, dependencies=[Depends(rate_limiter.check)])
async def convert_audio(payload: ConvertRequest) -> ConvertResponse:
    job_dir = get_job_dir(payload.job_id)
    meta = _load_job_meta(job_dir)
    input_path = job_dir / meta["input_filename"]
    if not input_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Original uploaded file is no longer available.",
        )

    return await run_in_threadpool(
        convert_job,
        payload.job_id,
        job_dir,
        input_path,
        meta["orig_stem"],
        meta["orig_ext"],
        payload.options,
    )


@app.get("/api/source/{job_id}")
async def preview_source(job_id: str) -> FileResponse:
    job_dir = get_job_dir(job_id)
    meta = _load_job_meta(job_dir)
    input_path = job_dir / meta["input_filename"]
    if not input_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Original uploaded file is no longer available.",
        )
    return FileResponse(path=input_path, filename=f"{meta['orig_stem']}{meta['orig_ext']}")


@app.get("/api/preview/{job_id}")
async def preview_output(job_id: str) -> FileResponse:
    job_dir = get_job_dir(job_id)
    _load_job_meta(job_dir)
    out_file = _find_primary_output(job_dir)
    return FileResponse(path=out_file, filename=out_file.name)


@app.get("/api/preview/{job_id}/part/{part_index}")
async def preview_part_output(job_id: str, part_index: int) -> FileResponse:
    job_dir = get_job_dir(job_id)
    _load_job_meta(job_dir)
    part_file = _find_part_output(job_dir, part_index)
    return FileResponse(path=part_file, filename=part_file.name)


@app.get("/api/download/{job_id}")
async def download_output(job_id: str) -> FileResponse:
    job_dir = get_job_dir(job_id)
    _load_job_meta(job_dir)
    out_file = _find_primary_output(job_dir)
    return FileResponse(
        path=out_file,
        filename=out_file.name,
        content_disposition_type="attachment",
        background=BackgroundTask(_delete_dir_sync, job_dir),
    )


@app.get("/api/download/{job_id}/part/{part_index}")
async def download_part_output(job_id: str, part_index: int) -> FileResponse:
    job_dir = get_job_dir(job_id)
    _load_job_meta(job_dir)
    part_file = _find_part_output(job_dir, part_index)
    return FileResponse(
        path=part_file,
        filename=part_file.name,
        content_disposition_type="attachment",
    )
