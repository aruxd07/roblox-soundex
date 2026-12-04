"""Pydantic schemas for Roblox Soundex API requests and responses."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class RuleCheck(BaseModel):
    rule: str
    passed: bool
    actual: str
    requirement: str
    reason: str | None = None


class AudioMetrics(BaseModel):
    filename: str
    container: str
    codec: str
    sample_rate: int
    channels: int
    channel_layout: str | None = None
    bit_depth: int | None = None
    sample_fmt: str | None = None
    duration_s: float
    size_bytes: int
    bitrate: int | None = None
    audio_stream_count: int = 1


class AnalyzeResponse(BaseModel):
    job_id: str
    metrics: AudioMetrics
    rules: list[RuleCheck]
    needs_conversion: bool
    requires_duration_choice: bool
    planned_actions: list[str]
    notices: list[str] = Field(default_factory=list)


class ConvertOptions(BaseModel):
    strip_metadata: bool = False
    duration_mode: Literal["none", "trim", "split"] = "none"
    trim_start: float | None = Field(default=None, ge=0.0)
    trim_end: float | None = Field(default=None, gt=0.0)
    split_points: list[float] | None = None
    speed: float = Field(default=1.0, ge=0.5, le=2.0)


class ConvertRequest(BaseModel):
    job_id: str
    options: ConvertOptions = Field(default_factory=ConvertOptions)


class ConvertedPartInfo(BaseModel):
    part_index: int
    filename: str
    metrics: AudioMetrics
    rules: list[RuleCheck]
    preview_url: str
    download_url: str


class ConvertResponse(BaseModel):
    job_id: str
    status: str
    message: str
    actions_taken: list[str]
    notices: list[str] = Field(default_factory=list)
    before: AudioMetrics
    after: AudioMetrics | None = None
    after_rules: list[RuleCheck] = Field(default_factory=list)
    preview_url: str | None = None
    download_url: str
    parts: list[ConvertedPartInfo] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str
    ffmpeg_available: bool
    ffprobe_available: bool
    soxr_available: bool
