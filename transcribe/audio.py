"""Media probing and normalisation via ffmpeg.

Everything the rest of the pipeline needs is derived here: a mono analysis WAV
for the transcriber, and a browser-playable rendition of whatever the user
uploaded (kept as video when the source had a video stream).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

ANALYSIS_SAMPLE_RATE = 22050

# Containers browsers play natively; anything else gets transcoded.
BROWSER_SAFE_VIDEO = {".mp4", ".webm", ".m4v"}
BROWSER_SAFE_AUDIO = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac"}


class MediaError(RuntimeError):
    pass


@dataclass
class MediaInfo:
    duration: float
    has_video: bool
    has_audio: bool


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-6:]
        raise MediaError("ffmpeg failed: " + " | ".join(tail))
    return proc


def ensure_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise MediaError(
                f"{tool} not found on PATH. Install ffmpeg to process uploads."
            )


def format_duration(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def probe(path: Path, *, max_duration_seconds: float | None = None) -> MediaInfo:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-print_format", "json",
            "-show_format", "-show_streams",
            str(path),
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise MediaError("Could not read that file - is it a valid media file?")

    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams", [])
    has_video = any(
        s.get("codec_type") == "video"
        # Cover art in an MP3 shows up as a video stream; ignore those.
        and s.get("disposition", {}).get("attached_pic", 0) == 0
        for s in streams
    )
    has_audio = any(s.get("codec_type") == "audio" for s in streams)

    try:
        duration = float(info.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        duration = 0.0

    if not has_audio:
        raise MediaError("That file has no audio track, so there is nothing to transcribe.")

    # Peak memory tracks the length of the recording, not the size of the file,
    # so the upload cap alone doesn't bound it: a 400 MB MP3 is several hours
    # of audio and would exhaust a small server. A duration limit does bound
    # it. Files that don't report a duration are let through - we have nothing
    # to test, and rejecting them would break otherwise valid uploads.
    if max_duration_seconds and duration > max_duration_seconds:
        raise MediaError(
            f"That recording is {format_duration(duration)} long, over the "
            f"{format_duration(max_duration_seconds)} limit. Transcription memory "
            "grows with length, so trim the clip to the section you want and "
            "upload that."
        )

    return MediaInfo(duration=duration, has_video=has_video, has_audio=has_audio)


def extract_analysis_wav(source: Path, dest: Path) -> Path:
    """Mono WAV at the rate basic-pitch expects internally."""
    _run([
        "ffmpeg", "-y", "-i", str(source),
        "-vn", "-ac", "1", "-ar", str(ANALYSIS_SAMPLE_RATE),
        "-c:a", "pcm_s16le",
        str(dest),
    ])
    return dest


def make_playback_media(source: Path, out_dir: Path, info: MediaInfo) -> tuple[Path, str]:
    """Return (path, media_kind) for the file the browser will play."""
    suffix = source.suffix.lower()

    if info.has_video:
        if suffix in BROWSER_SAFE_VIDEO:
            dest = out_dir / f"playback{suffix}"
            shutil.copy2(source, dest)
            return dest, "video"
        dest = out_dir / "playback.mp4"
        _run([
            "ffmpeg", "-y", "-i", str(source),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart",
            str(dest),
        ])
        return dest, "video"

    if suffix in BROWSER_SAFE_AUDIO:
        dest = out_dir / f"playback{suffix}"
        shutil.copy2(source, dest)
        return dest, "audio"

    dest = out_dir / "playback.m4a"
    _run([
        "ffmpeg", "-y", "-i", str(source),
        "-vn", "-c:a", "aac", "-b:a", "192k",
        str(dest),
    ])
    return dest, "audio"
