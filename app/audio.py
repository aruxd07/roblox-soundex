"""Audio probing, Roblox policy evaluation, and minimal-intervention ffmpeg conversion."""

from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException, status

from app.config import (
    FFMPEG_TIMEOUT_SECONDS,
    LOSSLESS_CODECS,
    ROBLOX_ALLOWED_CHANNELS,
    ROBLOX_ALLOWED_CODECS,
    ROBLOX_ALLOWED_CONTAINERS,
    ROBLOX_ALLOWED_EXTENSIONS,
    ROBLOX_MAX_DURATION_S,
    ROBLOX_MAX_SAMPLE_RATE,
    ROBLOX_MAX_SIZE_BYTES,
    ROBLOX_TARGET_SIZE_BYTES,
)
from app.models import (
    AudioMetrics,
    ConvertedPartInfo,
    ConvertOptions,
    ConvertResponse,
    RuleCheck,
)


def _run_subprocess(cmd: list[str], timeout: int = FFMPEG_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """Run an external binary with an explicit argument list (never shell=True)."""
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Required binary '{cmd[0]}' is not installed or not in PATH.",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Audio processing timed out after {timeout}s.",
        ) from exc


@lru_cache(maxsize=1)
def check_binaries() -> dict[str, bool]:
    """Detect ffmpeg, ffprobe, and libsoxr availability."""
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    ffprobe_ok = shutil.which("ffprobe") is not None
    soxr_ok = False
    if ffmpeg_ok:
        try:
            res = subprocess.run(
                ["ffmpeg", "-hide_banner", "-h", "filter=aresample"],
                capture_output=True,
                text=True,
                timeout=10,
                shell=False,
                check=False,
            )
            soxr_ok = "soxr" in (res.stdout + res.stderr).lower()
        except Exception:
            soxr_ok = False
    return {
        "ffmpeg_available": ffmpeg_ok,
        "ffprobe_available": ffprobe_ok,
        "soxr_available": soxr_ok,
    }


def _infer_bit_depth(stream: dict) -> int | None:
    for key in ("bits_per_raw_sample", "bits_per_sample"):
        val = stream.get(key)
        if val is not None:
            try:
                ival = int(val)
                if ival > 0:
                    return ival
            except (ValueError, TypeError):
                pass
    fmt = (stream.get("sample_fmt") or "").lower()
    if "s16" in fmt or "u16" in fmt:
        return 16
    if "s24" in fmt:
        return 24
    if "s32" in fmt or "flt" in fmt:
        return 32
    if "u8" in fmt:
        return 8
    return None


def _normalize_container(format_name: str, ext: str) -> str:
    """Map ffprobe format_name (comma-separated) + extension to a clean container name."""
    parts = {p.strip().lower() for p in format_name.split(",") if p.strip()}
    if "mp3" in parts:
        return "mp3"
    if "ogg" in parts:
        return "ogg"
    if "wav" in parts:
        return "wav"
    if "flac" in parts:
        return "flac"
    if ext.lstrip(".") in ROBLOX_ALLOWED_CONTAINERS and ext.lstrip(".") in parts:
        return ext.lstrip(".")
    return sorted(parts)[0] if parts else ext.lstrip(".")


def probe_audio(file_path: Path, display_filename: str | None = None) -> tuple[AudioMetrics, list[str]]:
    """Probe an audio file via ffprobe and return (AudioMetrics, notices)."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(file_path),
    ]
    res = _run_subprocess(cmd)
    if res.returncode != 0:
        err_msg = (res.stderr or "").strip().splitlines()[-1:] or ["Invalid or corrupted audio file."]
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"ffprobe could not read audio file: {err_msg[0]}",
        )

    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to parse ffprobe output.",
        ) from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="No audio stream found in the uploaded file.",
        )

    notices: list[str] = []
    if len(audio_streams) > 1:
        notices.append(
            f"File contains {len(audio_streams)} audio streams; only the first audio stream (index 0) will be used."
        )

    non_art_video = [
        s for s in streams
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
    ]
    if non_art_video:
        notices.append("File contains non-audio video streams; only the first audio stream will be kept.")

    primary = audio_streams[0]
    ext = file_path.suffix.lower()
    container = _normalize_container(fmt.get("format_name", ""), ext)
    codec = (primary.get("codec_name") or "unknown").lower()

    try:
        sample_rate = int(primary.get("sample_rate") or 0)
        channels = int(primary.get("channels") or 0)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Audio stream is missing valid sample rate or channel count.",
        ) from exc

    if sample_rate <= 0 or channels <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Audio stream has invalid sample rate or channel count.",
        )

    duration_raw = primary.get("duration") or fmt.get("duration") or 0.0
    try:
        duration_s = float(duration_raw)
    except (ValueError, TypeError):
        duration_s = 0.0

    if duration_s <= 0.0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Could not determine valid audio duration.",
        )

    size_bytes = file_path.stat().st_size
    bitrate_raw = primary.get("bit_rate") or fmt.get("bit_rate")
    bitrate = int(bitrate_raw) if bitrate_raw and str(bitrate_raw).isdigit() else None

    metrics = AudioMetrics(
        filename=display_filename or file_path.name,
        container=container,
        codec=codec,
        sample_rate=sample_rate,
        channels=channels,
        channel_layout=primary.get("channel_layout"),
        bit_depth=_infer_bit_depth(primary),
        sample_fmt=primary.get("sample_fmt"),
        duration_s=round(duration_s, 3),
        size_bytes=size_bytes,
        bitrate=bitrate,
        audio_stream_count=len(audio_streams),
    )
    return metrics, notices


def _format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _format_duration(seconds: float) -> str:
    mins = int(seconds // 60)
    secs = seconds % 60
    return f"{mins}:{secs:05.2f} ({seconds:.1f}s)"


def evaluate_rules(metrics: AudioMetrics, extension: str) -> list[RuleCheck]:
    """Evaluate all 5 Roblox audio upload policy rules."""
    ext_ok = extension.lower() in ROBLOX_ALLOWED_EXTENSIONS
    container_ok = metrics.container in ROBLOX_ALLOWED_CONTAINERS
    codec_ok = metrics.codec in ROBLOX_ALLOWED_CODECS
    format_ok = ext_ok and container_ok and codec_ok
    format_reason = None
    if not format_ok:
        format_reason = (
            f"Format '{extension}' ({metrics.container}/{metrics.codec}) is not one of Roblox's "
            "supported formats (.mp3, .ogg Vorbis, .wav PCM, .flac)."
        )

    size_ok = metrics.size_bytes < ROBLOX_MAX_SIZE_BYTES
    size_reason = (
        None
        if size_ok
        else f"File size {_format_mb(metrics.size_bytes)} must be strictly under 20.00 MB."
    )

    dur_ok = metrics.duration_s < ROBLOX_MAX_DURATION_S
    dur_reason = (
        None
        if dur_ok
        else f"Duration {_format_duration(metrics.duration_s)} is 7 minutes or longer (must be < 420s)."
    )

    sr_ok = metrics.sample_rate <= ROBLOX_MAX_SAMPLE_RATE
    sr_reason = (
        None
        if sr_ok
        else f"Sample rate {metrics.sample_rate} Hz exceeds 48,000 Hz."
    )

    ch_ok = metrics.channels in ROBLOX_ALLOWED_CHANNELS
    ch_reason = (
        None
        if ch_ok
        else f"Channel count {metrics.channels} is not supported (allowed: 1 mono, 2 stereo, 3 3.0, 6 5.1)."
    )

    return [
        RuleCheck(
            rule="Format & Codec",
            passed=format_ok,
            actual=f"{extension} ({metrics.container}/{metrics.codec})",
            requirement=".mp3, .ogg (Vorbis), .wav (PCM), or .flac",
            reason=format_reason,
        ),
        RuleCheck(
            rule="File Size",
            passed=size_ok,
            actual=_format_mb(metrics.size_bytes),
            requirement="< 20.00 MB",
            reason=size_reason,
        ),
        RuleCheck(
            rule="Duration",
            passed=dur_ok,
            actual=_format_duration(metrics.duration_s),
            requirement="< 7:00 (420s)",
            reason=dur_reason,
        ),
        RuleCheck(
            rule="Sample Rate",
            passed=sr_ok,
            actual=f"{metrics.sample_rate:,} Hz",
            requirement="<= 48,000 Hz",
            reason=sr_reason,
        ),
        RuleCheck(
            rule="Channels",
            passed=ch_ok,
            actual=f"{metrics.channels} ch" + (f" ({metrics.channel_layout})" if metrics.channel_layout else ""),
            requirement="1 (Mono), 2 (Stereo), 3 (3.0), or 6 (5.1)",
            reason=ch_reason,
        ),
    ]


def build_plan(metrics: AudioMetrics, extension: str) -> tuple[bool, bool, list[str]]:
    """Build minimal-intervention conversion plan without modifying audio unnecessarily."""
    rules = evaluate_rules(metrics, extension)
    all_passed = all(r.passed for r in rules)
    requires_duration_choice = metrics.duration_s >= ROBLOX_MAX_DURATION_S

    if all_passed and metrics.audio_stream_count == 1:
        return False, False, ["Passthrough — file already meets all Roblox audio requirements."]

    actions: list[str] = []
    if metrics.audio_stream_count > 1:
        actions.append("Select first audio stream only (-map 0:a:0).")

    if metrics.sample_rate > ROBLOX_MAX_SAMPLE_RATE:
        resampler = "soxr" if check_binaries()["soxr_available"] else "swr"
        actions.append(f"Resample {metrics.sample_rate:,} Hz -> 48,000 Hz using {resampler}.")

    if metrics.channels not in ROBLOX_ALLOWED_CHANNELS:
        actions.append(f"Downmix {metrics.channels} channels -> 2 (stereo) via standard ffmpeg downmix.")

    if requires_duration_choice:
        actions.append("Duration >= 7 min: awaiting user choice to trim or split into < 7 min parts.")

    format_ok = rules[0].passed
    size_ok = rules[1].passed
    if not format_ok or not size_ok:
        if metrics.codec in LOSSLESS_CODECS:
            actions.append(
                "Re-encode/package to lossless FLAC (level 8) if under 19.5 MB, "
                "else OGG Vorbis (highest -q:a 10..3 under 19.5 MB), else MP3 VBR."
            )
        else:
            actions.append(
                "Encode to OGG Vorbis (highest -q:a 10..3 under 19.5 MB), or fallback to MP3 VBR."
            )

    if not actions:
        actions.append("Passthrough — file already meets all Roblox audio requirements.")

    return True, requires_duration_choice, actions


def _run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    res = _run_subprocess(cmd)
    if res.returncode != 0:
        err = (res.stderr or "").strip() or "ffmpeg conversion failed."
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Audio conversion error: {err}",
        )


def _lossless_target_for_input(codec: str, ext: str, sample_fmt: str | None) -> tuple[str, list[str]]:
    """Choose lossless output extension and codec args preserving sample format where possible."""
    if ext == ".wav" and codec.startswith("pcm_"):
        return ".wav", ["-c:a", codec]
    if ext == ".flac" or codec == "flac":
        args = ["-c:a", "flac", "-compression_level", "8"]
        if sample_fmt in ("s16", "s32"):
            args.extend(["-sample_fmt", sample_fmt])
        return ".flac", args
    # Other lossless (e.g. aiff, alac) -> flac preserves lossless quality cleanly
    return ".flac", ["-c:a", "flac", "-compression_level", "8"]


def _encode_under_size_limit(
    source_path: Path,
    work_dir: Path,
    base_name: str,
    common_input_args: list[str],
    common_filter_args: list[str],
    meta_args: list[str],
    is_lossless: bool,
) -> tuple[Path, str]:
    """Step 5: Re-encode to best-quality option that fits under 19.5 MB."""
    # 1. Try FLAC level 8 first if source is lossless
    if is_lossless:
        flac_out = work_dir / f"{base_name}.flac"
        _run_ffmpeg([
            *common_input_args,
            "-i", str(source_path),
            "-map", "0:a:0",
            *common_filter_args,
            "-c:a", "flac", "-compression_level", "8",
            *meta_args,
            str(flac_out),
        ])
        if flac_out.stat().st_size < ROBLOX_TARGET_SIZE_BYTES:
            return flac_out, "Encoded to lossless FLAC (compression_level 8) under 19.5 MB."
        flac_out.unlink(missing_ok=True)

    # 2. Binary search OGG Vorbis -q:a from 10 down to 3
    best_ogg_path: Path | None = None
    best_ogg_q: int | None = None
    low, high = 3, 10
    while low <= high:
        mid = (low + high) // 2
        candidate = work_dir / f"{base_name}_q{mid}.ogg"
        try:
            _run_ffmpeg([
                *common_input_args,
                "-i", str(source_path),
                "-map", "0:a:0",
                *common_filter_args,
                "-c:a", "libvorbis", "-q:a", str(mid),
                *meta_args,
                str(candidate),
            ])
            if candidate.stat().st_size < ROBLOX_TARGET_SIZE_BYTES:
                if best_ogg_path is not None:
                    best_ogg_path.unlink(missing_ok=True)
                best_ogg_path = candidate
                best_ogg_q = mid
                low = mid + 1  # Try higher quality
            else:
                candidate.unlink(missing_ok=True)
                high = mid - 1  # Need smaller size
        except HTTPException:
            candidate.unlink(missing_ok=True)
            if best_ogg_path is not None:
                best_ogg_path.unlink(missing_ok=True)
            best_ogg_path = None
            break

    if best_ogg_path is not None and best_ogg_q is not None:
        final_ogg = work_dir / f"{base_name}.ogg"
        best_ogg_path.replace(final_ogg)
        return final_ogg, f"Encoded to OGG Vorbis (libvorbis -q:a {best_ogg_q}) under 19.5 MB."

    # 3. Fallback: MP3 VBR (libmp3lame -q:a 0..9, where 0 is highest quality)
    best_mp3_path: Path | None = None
    best_mp3_q: int | None = None
    low, high = 0, 9  # 0 = best, 9 = smallest
    while low <= high:
        mid = (low + high) // 2
        candidate = work_dir / f"{base_name}_mp3q{mid}.mp3"
        _run_ffmpeg([
            *common_input_args,
            "-i", str(source_path),
            "-map", "0:a:0",
            *common_filter_args,
            "-c:a", "libmp3lame", "-q:a", str(mid),
            *meta_args,
            str(candidate),
        ])
        if candidate.stat().st_size < ROBLOX_TARGET_SIZE_BYTES:
            if best_mp3_path is not None:
                best_mp3_path.unlink(missing_ok=True)
            best_mp3_path = candidate
            best_mp3_q = mid
            high = mid - 1  # Try higher quality (lower q number)
        else:
            candidate.unlink(missing_ok=True)
            low = mid + 1  # Need smaller size

    if best_mp3_path is not None and best_mp3_q is not None:
        final_mp3 = work_dir / f"{base_name}.mp3"
        best_mp3_path.replace(final_mp3)
        return final_mp3, f"Encoded to MP3 VBR (libmp3lame -q:a {best_mp3_q}) under 19.5 MB."

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Could not compress audio below 19.5 MB even at lowest VBR quality.",
    )


def _process_single_segment(
    input_path: Path,
    work_dir: Path,
    out_stem: str,
    orig_ext: str,
    metrics: AudioMetrics,
    options: ConvertOptions,
    segment_bounds: tuple[float, float] | None = None,
) -> tuple[Path, list[str]]:
    """Process the full audio or one trimmed/split segment through steps 1-6."""
    actions_taken: list[str] = []
    rules = evaluate_rules(metrics, orig_ext)
    all_passed = all(r.passed for r in rules)

    meta_args = ["-map_metadata", "-1", "-vn"] if options.strip_metadata else ["-vn"]
    if options.strip_metadata:
        actions_taken.append("Stripped metadata and embedded cover art.")

    has_speed = abs(options.speed - 1.0) > 1e-3

    # Step 1: Passthrough if compliant, no trim/split, and normal speed
    if all_passed and segment_bounds is None and not has_speed:
        out_path = work_dir / f"{out_stem}{orig_ext}"
        if not options.strip_metadata and metrics.audio_stream_count == 1:
            shutil.copy2(input_path, out_path)
            actions_taken.append("Passthrough: original file copied without re-encoding.")
            return out_path, actions_taken
        # Stream copy to strip metadata or extra streams without re-encoding
        _run_ffmpeg(["-i", str(input_path), "-map", "0:a:0", "-c:a", "copy", *meta_args, str(out_path)])
        actions_taken.append("Stream-copied audio without re-encoding.")
        return out_path, actions_taken

    input_args: list[str] = []
    if segment_bounds is not None:
        start_s, end_s = segment_bounds
        input_args.extend(["-ss", f"{start_s:.3f}", "-to", f"{end_s:.3f}"])
        actions_taken.append(f"Trimmed/selected segment {start_s:.2f}s -> {end_s:.2f}s.")

    # If format, sample rate, channels, and speed are already valid and only trim/split was requested,
    # try stream copy first if size < 20 MB!
    format_ok = rules[0].passed
    sr_ok = rules[3].passed
    ch_ok = rules[4].passed
    if segment_bounds is not None and not has_speed and format_ok and sr_ok and ch_ok:
        copy_out = work_dir / f"{out_stem}{orig_ext}"
        _run_ffmpeg([*input_args, "-i", str(input_path), "-map", "0:a:0", "-c:a", "copy", *meta_args, str(copy_out)])
        if copy_out.stat().st_size < ROBLOX_MAX_SIZE_BYTES:
            actions_taken.append("Stream-copied segment without re-encoding.")
            return copy_out, actions_taken
        copy_out.unlink(missing_ok=True)

    filter_args: list[str] = []
    af_filters: list[str] = []

    # Step 2: Sample rate > 48k -> resample to 48000
    if metrics.sample_rate > ROBLOX_MAX_SAMPLE_RATE:
        if check_binaries()["soxr_available"]:
            af_filters.append("aresample=48000:resampler=soxr")
            actions_taken.append(f"Resampled {metrics.sample_rate:,} Hz -> 48,000 Hz using soxr.")
        else:
            filter_args.extend(["-ar", "48000"])
            actions_taken.append(f"Resampled {metrics.sample_rate:,} Hz -> 48,000 Hz using swr.")

    # User-selected speed adjustment (0.5x - 2.0x)
    if has_speed:
        af_filters.append(f"atempo={options.speed:.3f}")
        actions_taken.append(f"Adjusted playback speed to {options.speed:.2f}x.")

    if af_filters:
        filter_args.extend(["-af", ",".join(af_filters)])

    # Step 3: Channels not in {1, 2, 3, 6} -> downmix to stereo
    if metrics.channels not in ROBLOX_ALLOWED_CHANNELS:
        filter_args.extend(["-ac", "2"])
        actions_taken.append(f"Downmixed {metrics.channels} channels -> 2 (stereo).")

    is_lossless = metrics.codec in LOSSLESS_CODECS

    # If format is lossless or already valid and size is likely under 20 MB, try preserving codec first
    if is_lossless and (format_ok or orig_ext in (".wav", ".flac", ".aiff", ".aif")):
        target_ext, codec_args = _lossless_target_for_input(metrics.codec, orig_ext, metrics.sample_fmt)
        candidate = work_dir / f"{out_stem}{target_ext}"
        _run_ffmpeg([
            *input_args,
            "-i", str(input_path),
            "-map", "0:a:0",
            *filter_args,
            *codec_args,
            *meta_args,
            str(candidate),
        ])
        if candidate.stat().st_size < ROBLOX_MAX_SIZE_BYTES:
            actions_taken.append(f"Kept lossless codec ({codec_args[1]}).")
            return candidate, actions_taken
        candidate.unlink(missing_ok=True)
    elif format_ok and metrics.size_bytes < ROBLOX_MAX_SIZE_BYTES and (not sr_ok or not ch_ok or has_speed):
        # Lossy format (mp3/ogg) needed resample, downmix, or speed change; keep same codec at high quality
        codec_args = ["-c:a", "libmp3lame", "-q:a", "0"] if orig_ext == ".mp3" else ["-c:a", "libvorbis", "-q:a", "8"]
        candidate = work_dir / f"{out_stem}{orig_ext}"
        _run_ffmpeg([
            *input_args,
            "-i", str(input_path),
            "-map", "0:a:0",
            *filter_args,
            *codec_args,
            *meta_args,
            str(candidate),
        ])
        if candidate.stat().st_size < ROBLOX_MAX_SIZE_BYTES:
            actions_taken.append(f"Re-encoded with {codec_args[1]}.")
            return candidate, actions_taken
        candidate.unlink(missing_ok=True)

    # Step 5: Fit under 19.5 MB with best quality
    out_path, encode_msg = _encode_under_size_limit(
        source_path=input_path,
        work_dir=work_dir,
        base_name=out_stem,
        common_input_args=input_args,
        common_filter_args=filter_args,
        meta_args=meta_args,
        is_lossless=is_lossless,
    )
    actions_taken.append(encode_msg)
    return out_path, actions_taken


def _validate_duration_options(duration_s: float, options: ConvertOptions) -> list[tuple[float, float]] | None:
    """Validate trim/split choices when duration >= 420s (or when user explicitly chooses trim/split)."""
    effective_full = duration_s / options.speed
    if effective_full >= ROBLOX_MAX_DURATION_S and options.duration_mode == "none":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Audio duration ({effective_full:.1f}s) is 7 minutes or longer. "
                "Choose 'trim' (start/end < 420s) or 'split' (split points with each part < 420s)."
            ),
        )

    if options.duration_mode == "none":
        return None

    if options.duration_mode == "trim":
        start = options.trim_start if options.trim_start is not None else 0.0
        end = options.trim_end if options.trim_end is not None else duration_s
        if end <= start or end > duration_s + 0.05:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid trim range: ensure 0 <= trim_start < trim_end <= duration.",
            )
        end = min(end, duration_s)
        if ((end - start) / options.speed) >= ROBLOX_MAX_DURATION_S:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Resulting trimmed duration must be strictly under 7 minutes (420 seconds).",
            )
        if start <= 0.01 and abs(end - duration_s) <= 0.05:
            return None
        return [(start, end)]

    if options.duration_mode == "split":
        pts = sorted({round(p, 3) for p in (options.split_points or []) if 0.0 < p < duration_s})
        if not pts:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Provide at least one valid split point between 0 and the audio duration.",
            )
        bounds: list[tuple[float, float]] = []
        prev = 0.0
        for p in pts:
            bounds.append((prev, p))
            prev = p
        bounds.append((prev, duration_s))
        for idx, (s, e) in enumerate(bounds, start=1):
            if ((e - s) / options.speed) >= ROBLOX_MAX_DURATION_S:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Split part {idx} ({(e - s) / options.speed:.1f}s) is >= 420s. Add another split point.",
                )
        return bounds

    return None


def convert_job(
    job_id: str,
    job_dir: Path,
    input_path: Path,
    orig_stem: str,
    orig_ext: str,
    options: ConvertOptions,
) -> ConvertResponse:
    """Re-analyze input, apply minimal-intervention conversion, and re-probe to verify compliance."""
    before_metrics, notices = probe_audio(input_path, display_filename=f"{orig_stem}{orig_ext}")
    segments = _validate_duration_options(before_metrics.duration_s, options)

    out_dir = job_dir / "output"
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    if segments is None or len(segments) == 1:
        bounds = segments[0] if segments else None
        out_stem = f"{orig_stem}_roblox-ready"
        out_path, actions_taken = _process_single_segment(
            input_path=input_path,
            work_dir=out_dir,
            out_stem=out_stem,
            orig_ext=orig_ext,
            metrics=before_metrics,
            options=options,
            segment_bounds=bounds,
        )
        after_metrics, _ = probe_audio(out_path, display_filename=out_path.name)
        after_rules = evaluate_rules(after_metrics, out_path.suffix.lower())
        if not all(r.passed for r in after_rules):
            failed = [f"{r.rule}: {r.reason}" for r in after_rules if not r.passed]
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Post-conversion verification failed: {'; '.join(failed)}",
            )

        is_passthrough = (
            all(r.passed for r in evaluate_rules(before_metrics, orig_ext))
            and not options.strip_metadata
            and bounds is None
            and abs(options.speed - 1.0) <= 1e-3
            and before_metrics.audio_stream_count == 1
        )
        message = (
            "Already compliant — no re-encoding needed."
            if is_passthrough
            else "Converted and verified against all Roblox audio policies."
        )
        return ConvertResponse(
            job_id=job_id,
            status="passthrough" if is_passthrough else "converted",
            message=message,
            actions_taken=actions_taken,
            notices=notices,
            before=before_metrics,
            after=after_metrics,
            after_rules=after_rules,
            preview_url=f"/api/preview/{job_id}",
            download_url=f"/api/download/{job_id}",
        )

    # Multi-part split
    parts_info: list[ConvertedPartInfo] = []
    all_actions: list[str] = []
    part_paths: list[Path] = []
    for idx, bounds in enumerate(segments, start=1):
        out_stem = f"{orig_stem}_roblox-ready_part{idx}"
        out_path, seg_actions = _process_single_segment(
            input_path=input_path,
            work_dir=out_dir,
            out_stem=out_stem,
            orig_ext=orig_ext,
            metrics=before_metrics,
            options=options,
            segment_bounds=bounds,
        )
        part_metrics, _ = probe_audio(out_path, display_filename=out_path.name)
        part_rules = evaluate_rules(part_metrics, out_path.suffix.lower())
        if not all(r.passed for r in part_rules):
            failed = [f"{r.rule}: {r.reason}" for r in part_rules if not r.passed]
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Part {idx} failed verification: {'; '.join(failed)}",
            )
        part_paths.append(out_path)
        all_actions.extend([f"Part {idx}: {a}" for a in seg_actions])
        parts_info.append(
            ConvertedPartInfo(
                part_index=idx,
                filename=out_path.name,
                metrics=part_metrics,
                rules=part_rules,
                preview_url=f"/api/preview/{job_id}/part/{idx}",
                download_url=f"/api/download/{job_id}/part/{idx}",
            )
        )

    zip_path = out_dir / f"{orig_stem}_roblox-ready_parts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for p in part_paths:
            zf.write(p, arcname=p.name)

    return ConvertResponse(
        job_id=job_id,
        status="split",
        message=f"Split into {len(parts_info)} compliant parts and verified.",
        actions_taken=all_actions,
        notices=notices,
        before=before_metrics,
        after=parts_info[0].metrics,
        after_rules=parts_info[0].rules,
        preview_url=parts_info[0].preview_url,
        download_url=f"/api/download/{job_id}",
        parts=parts_info,
    )
