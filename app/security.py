"""Security helpers: filename sanitization, UUID job paths, magic bytes, rate limiting."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path

from fastapi import HTTPException, Request, UploadFile, status

from app.config import (
    ACCEPTED_INPUT_EXTENSIONS,
    MAX_UPLOAD_BYTES,
    RATE_LIMIT_REQUESTS,
    RATE_LIMIT_WINDOW_SECONDS,
    TEMP_ROOT,
    UPLOAD_CHUNK_BYTES,
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_filename(raw_name: str | None) -> tuple[str, str]:
    """Return (sanitized_stem, lowercase_extension) safe for filesystem use."""
    name = Path(raw_name or "audio.mp3").name
    stem = Path(name).stem
    ext = Path(name).suffix.lower()

    stem = _SAFE_NAME_RE.sub("_", stem).strip("._-")
    if not stem:
        stem = "audio"
    stem = stem[:80]

    if ext not in ACCEPTED_INPUT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=(
                f"Unsupported file extension '{ext or '(none)'}'. "
                f"Allowed extensions: {', '.join(sorted(ACCEPTED_INPUT_EXTENSIONS))}"
            ),
        )
    return stem, ext


def get_job_dir(job_id: str) -> Path:
    """Validate UUID job_id and return its isolated directory under TEMP_ROOT."""
    try:
        parsed = uuid.UUID(job_id, version=4)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid job_id format.",
        ) from exc

    if str(parsed) != job_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid job_id format.",
        )

    root = TEMP_ROOT.resolve()
    job_dir = (root / job_id).resolve()
    if job_dir.parent != root:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid job path.",
        )
    return job_dir


def check_audio_magic_bytes(file_path: Path) -> bool:
    """Quick magic-byte check to reject obvious non-audio files before ffprobe."""
    try:
        with file_path.open("rb") as f:
            header = f.read(32)
    except OSError:
        return False

    if len(header) < 4:
        return False

    # MP3: ID3 tag or MPEG frame sync
    if header.startswith(b"ID3"):
        return True
    if header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        return True
    # OGG / Opus
    if header.startswith(b"OggS"):
        return True
    # FLAC
    if header.startswith(b"fLaC"):
        return True
    # WAV (RIFF....WAVE)
    if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WAVE":
        return True
    # AIFF (FORM....AIFF / AIFC)
    if header.startswith(b"FORM") and len(header) >= 12 and header[8:12] in (b"AIFF", b"AIFC"):
        return True
    # M4A / MP4 audio (ftyp box at offset 4)
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return True
    # WMA / ASF
    if header.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return True

    return False


async def stream_upload_to_disk(upload_file: UploadFile, dest_path: Path) -> int:
    """Stream an UploadFile to disk in chunks, enforcing MAX_UPLOAD_BYTES."""
    total_bytes = 0
    try:
        with dest_path.open("wb") as out:
            while True:
                chunk = await upload_file.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"File exceeds maximum server upload limit of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
                    )
                out.write(chunk)
    except HTTPException:
        dest_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save uploaded file.",
        ) from exc

    if total_bytes == 0:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty.",
        )
    return total_bytes


class InMemoryRateLimiter:
    """Simple per-IP sliding-window rate limiter."""

    def __init__(
        self,
        max_requests: int = RATE_LIMIT_REQUESTS,
        window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = asyncio.Lock()

    async def check(self, request: Request) -> None:
        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - self.window_seconds

        async with self._lock:
            dq = self._hits[client_ip]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - dq[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded ({self.max_requests} requests/min). Try again in {retry_after}s.",
                    headers={"Retry-After": str(retry_after)},
                )
            dq.append(now)

            # Prune stale keys periodically
            if len(self._hits) > 1024:
                stale = [ip for ip, times in self._hits.items() if not times or times[-1] <= cutoff]
                for ip in stale:
                    del self._hits[ip]
