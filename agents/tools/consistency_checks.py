"""
Cross-segment consistency checks for long-form clips.

A long clip is built from several separately generated segments. Each
segment can pass its own QA and still not match its neighbours: a different
resolution or frame rate means a visible jump at the cut, and a loudness
step means the viewer reaches for the volume control. These checks compare
the raw segment outputs before they are stitched.

What it measures: resolution, frame rate, audio sample rate and integrated
loudness (EBU R128 via ffmpeg loudnorm) across segments.
What it does not measure: colour grading drift, lighting changes, or
whether the person looks the same from segment to segment.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)


class ConsistencyCheckError(Exception):
    """The check itself could not run (ffprobe/ffmpeg missing, unreadable file)."""


@dataclass
class SegmentMedia:
    path: str
    width: int
    height: int
    fps: float
    duration_s: float
    audio_sample_rate: int | None
    loudness_lufs: float | None  # None = could not measure; -inf = silent

    def to_dict(self) -> dict:
        d = asdict(self)
        if d["loudness_lufs"] is not None and math.isinf(d["loudness_lufs"]):
            d["loudness_lufs"] = "-inf"
        return d


@dataclass
class ConsistencyResult:
    ok: bool
    issues: list[str] = field(default_factory=list)
    loudness_spread_lu: float | None = None
    segments: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_fraction(value: str) -> float:
    try:
        num, _, den = value.partition("/")
        return float(num) / float(den) if den else float(num)
    except (ValueError, ZeroDivisionError):
        return 0.0


def measure_loudness(path: Path) -> float | None:
    """Integrated loudness in LUFS, or None if it cannot be measured."""
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ConsistencyCheckError(f"ffmpeg loudness measurement failed on {path}: {exc}") from exc
    blocks = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", result.stderr, flags=re.S)
    if result.returncode != 0 or not blocks:
        return None
    try:
        return float(json.loads(blocks[-1])["input_i"])
    except (ValueError, KeyError):
        return None


def probe_media(path: str | Path) -> SegmentMedia:
    path = Path(path)
    cmd = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise ConsistencyCheckError(f"ffprobe failed on {path}: {exc}") from exc
    if result.returncode != 0:
        raise ConsistencyCheckError(f"ffprobe failed on {path}: {result.stderr.strip()}")
    try:
        data = json.loads(result.stdout)
        streams = data["streams"]
        video = next(s for s in streams if s.get("codec_type") == "video")
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        return SegmentMedia(
            path=str(path),
            width=int(video["width"]),
            height=int(video["height"]),
            fps=_parse_fraction(video.get("avg_frame_rate", "0/1")),
            duration_s=float(data["format"]["duration"]),
            audio_sample_rate=int(audio["sample_rate"]) if audio else None,
            loudness_lufs=measure_loudness(path) if audio else None,
        )
    except (KeyError, StopIteration, ValueError, json.JSONDecodeError) as exc:
        raise ConsistencyCheckError(f"Could not read media details for {path}: {exc}") from exc


def check_consistency(
    segments: list[SegmentMedia],
    max_loudness_spread_lu: float | None = None,
    max_fps_delta: float | None = None,
) -> ConsistencyResult:
    max_spread = settings.consistency_max_loudness_spread_lu if max_loudness_spread_lu is None else max_loudness_spread_lu
    max_fps = settings.consistency_max_fps_delta if max_fps_delta is None else max_fps_delta

    issues: list[str] = []
    if len(segments) < 2:
        return ConsistencyResult(ok=True, segments=[s.to_dict() for s in segments])

    ref = segments[0]
    for i, seg in enumerate(segments[1:], start=1):
        if (seg.width, seg.height) != (ref.width, ref.height):
            issues.append(
                f"Segment {i} is {seg.width}x{seg.height}, segment 0 is {ref.width}x{ref.height}: "
                "visible jump at the cut."
            )
        if abs(seg.fps - ref.fps) > max_fps:
            issues.append(f"Segment {i} runs at {seg.fps:.2f} fps, segment 0 at {ref.fps:.2f} fps.")
        if seg.audio_sample_rate != ref.audio_sample_rate:
            issues.append(
                f"Segment {i} audio is {seg.audio_sample_rate} Hz, segment 0 is {ref.audio_sample_rate} Hz."
            )

    measured = [(i, s.loudness_lufs) for i, s in enumerate(segments) if s.loudness_lufs is not None]
    silent = [i for i, lufs in measured if math.isinf(lufs)]
    for i in silent:
        issues.append(f"Segment {i} is silent.")
    finite = [lufs for _, lufs in measured if not math.isinf(lufs)]
    spread = None
    if len(finite) >= 2:
        spread = max(finite) - min(finite)
        if spread > max_spread:
            issues.append(
                f"Loudness differs by {spread:.1f} LU across segments (limit {max_spread:.1f} LU)."
            )
    unmeasured = [i for i, s in enumerate(segments) if s.audio_sample_rate is not None and s.loudness_lufs is None]
    for i in unmeasured:
        issues.append(f"Loudness of segment {i} could not be measured.")

    return ConsistencyResult(
        ok=not issues,
        issues=issues,
        loudness_spread_lu=round(spread, 2) if spread is not None else None,
        segments=[s.to_dict() for s in segments],
    )


def run_consistency_checks(segment_paths: list[str | Path]) -> ConsistencyResult:
    segments = [probe_media(p) for p in segment_paths]
    result = check_consistency(segments)
    logger.info("Consistency check over %d segments: ok=%s issues=%d", len(segments), result.ok, len(result.issues))
    return result
