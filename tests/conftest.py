"""Shared pytest setup so the suite passes on a clean clone.

Some tests need a source read and a reference clip on disk. Those files are
git-ignored (they are personal recordings), so a fresh clone would not have
them. When they are missing, this builds short synthetic stand-ins with ffmpeg
in the same git-ignored locations. Real files are never overwritten.

The stand-ins are a sine tone and a test pattern with no face. Tests that
reach the face check therefore land on "needs_review", which those tests
already accept. Nothing here is a quality result for real footage.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
ROOT_AUDIO = ROOT / "test_read.mp3"
SAMPLE_AUDIO = ROOT / "audio_samples" / "input" / "test_read.mp3"
SAMPLE_VIDEO = ROOT / "video_samples" / "input" / "clip1_fixed.mp4"
SAMPLE_SECONDS = 10


def _build(dest: Path, builder: Callable[[Path], object]) -> None:
    """Write to a temp name first so parallel workers never see a half file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f"{os.getpid()}.tmp{dest.suffix}")
    builder(tmp)
    os.replace(tmp, dest)


@pytest.fixture(scope="session", autouse=True)
def sample_media() -> None:
    import media_helpers  # imported here: it sets placeholder API settings

    if not ROOT_AUDIO.exists() and not SAMPLE_AUDIO.exists():
        _build(SAMPLE_AUDIO, lambda p: media_helpers.make_audio(p, [("tone", SAMPLE_SECONDS)]))
    if not SAMPLE_VIDEO.exists():
        _build(SAMPLE_VIDEO, lambda p: media_helpers.make_video(p, SAMPLE_SECONDS))
