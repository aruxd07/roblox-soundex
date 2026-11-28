"""Application configuration and Roblox audio policy constants."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Server & upload limits
MAX_UPLOAD_BYTES: int = 200 * 1024 * 1024  # 200 MB
UPLOAD_CHUNK_BYTES: int = 1024 * 1024     # 1 MB chunks
FFMPEG_TIMEOUT_SECONDS: int = 120
JOB_TTL_SECONDS: int = 30 * 60            # 30 minutes
CLEANUP_INTERVAL_SECONDS: int = 60

# Rate limiting
RATE_LIMIT_REQUESTS: int = 10
RATE_LIMIT_WINDOW_SECONDS: int = 60

# Roblox policy limits
ROBLOX_ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".mp3", ".ogg", ".wav", ".flac"})
# Additional audio containers accepted for input conversion into a Roblox-compliant format
ACCEPTED_INPUT_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".ogg", ".wav", ".flac", ".m4a", ".aac", ".opus", ".aiff", ".aif", ".wma"}
)
ROBLOX_ALLOWED_CODECS: frozenset[str] = frozenset(
    {"mp3", "vorbis", "flac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_u8", "pcm_f32le"}
)
ROBLOX_ALLOWED_CONTAINERS: frozenset[str] = frozenset({"mp3", "ogg", "wav", "flac"})
ROBLOX_MAX_SIZE_BYTES: int = 20 * 1024 * 1024          # 20 MB hard cap
ROBLOX_TARGET_SIZE_BYTES: int = int(19.5 * 1024 * 1024)  # 19.5 MB safe target
ROBLOX_MAX_DURATION_S: float = 420.0                   # < 7 minutes
ROBLOX_MAX_SAMPLE_RATE: int = 48000                    # <= 48 kHz
ROBLOX_ALLOWED_CHANNELS: frozenset[int] = frozenset({1, 2, 3, 6})

# Lossless codecs/containers for step 5 decision
LOSSLESS_CODECS: frozenset[str] = frozenset(
    {"flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_u8", "pcm_f32le", "pcm_s16be", "pcm_s24be"}
)

# Temp workspace root
TEMP_ROOT: Path = Path(os.environ.get("SOUNDEX_TEMP_DIR", Path(tempfile.gettempdir()) / "roblox_soundex"))

# CORS origins
ALLOWED_ORIGINS: list[str] = [
    origin.strip()
    for origin in os.environ.get(
        "SOUNDEX_ALLOWED_ORIGINS",
        "http://127.0.0.1:8000,http://localhost:8000",
    ).split(",")
    if origin.strip()
]
