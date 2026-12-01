"""Synthetic audio/video builders so tests run real ffmpeg without sample files."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

# Settings requires these two; harmless defaults when no .env is present.
os.environ.setdefault("ELEVENLABS_API_KEY", "test-key")
os.environ.setdefault("ELEVENLABS_TARGET_VOICE_ID", "test-voice")


def _ffmpeg(args: list[str]) -> None:
    result = subprocess.run(["ffmpeg", "-y", "-v", "error", *args], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


def make_audio(path: Path, parts: list[tuple[str, float]]) -> Path:
    """parts: [("tone", seconds), ("silence", seconds), ...] -> mono 44.1 kHz mp3."""
    inputs: list[str] = []
    for kind, seconds in parts:
        if kind == "tone":
            inputs += ["-t", str(seconds), "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100"]
        else:
            inputs += ["-t", str(seconds), "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono"]
    labels = "".join(f"[{i}:a]" for i in range(len(parts)))
    _ffmpeg([*inputs, "-filter_complex", f"{labels}concat=n={len(parts)}:v=0:a=1[a]", "-map", "[a]", str(path)])
    return path


def make_video(
    path: Path,
    seconds: float,
    size: str = "320x240",
    fps: int = 25,
    volume: float = 1.0,
    sample_rate: int = 44100,
) -> Path:
    _ffmpeg(
        [
            "-f", "lavfi", "-i", f"testsrc=size={size}:rate={fps}:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration={seconds}",
            "-af", f"volume={volume}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ]
    )
    return path


def make_fake_runner(calls: list[str], fail_index: int | None = None, review_index: int | None = None):
    """Stand-in for run_pipeline: real ffmpeg muxing, no provider API calls."""

    def run(job_id, source_audio_path, reference_video_path, output_dir, voice_params=None, lipsync_model="lipsync-2"):
        calls.append(job_id)
        idx = int(job_id[-2:])
        if fail_index == idx:
            return {"status": "failed", "error": "simulated provider rejection", "error_stage": "lipsync",
                    "lipsync_output_path": None, "qa": None}
        out = Path(output_dir) / f"{job_id}_lipsync.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        _ffmpeg(
            [
                "-i", reference_video_path, "-i", source_audio_path, "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-shortest", str(out),
            ]
        )
        status = "needs_review" if review_index == idx else "completed"
        return {"status": status, "error": None, "error_stage": None,
                "lipsync_output_path": str(out), "qa": {"passed": status == "completed"}}

    return run
