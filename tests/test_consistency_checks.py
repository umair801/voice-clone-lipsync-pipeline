import math

import media_helpers
from agents.tools.consistency_checks import SegmentMedia, check_consistency, run_consistency_checks


def seg(width=320, height=240, fps=25.0, sr=44100, lufs=-20.0):
    return SegmentMedia("x.mp4", width, height, fps, 5.0, sr, lufs)


def test_matching_segments_pass():
    result = check_consistency([seg(), seg(lufs=-20.5), seg(lufs=-19.5)])
    assert result.ok
    assert result.loudness_spread_lu == 1.0


def test_resolution_mismatch_flagged():
    result = check_consistency([seg(), seg(width=640, height=480)])
    assert not result.ok
    assert "640x480" in result.issues[0]


def test_fps_mismatch_flagged():
    result = check_consistency([seg(), seg(fps=30.0)])
    assert not result.ok and "fps" in result.issues[0]


def test_loudness_step_flagged():
    result = check_consistency([seg(lufs=-18.0), seg(lufs=-30.0)])
    assert not result.ok
    assert result.loudness_spread_lu == 12.0


def test_silent_segment_flagged():
    result = check_consistency([seg(), seg(lufs=-math.inf)])
    assert not result.ok and "silent" in result.issues[0]


def test_unmeasurable_loudness_flagged_not_ignored():
    result = check_consistency([seg(), seg(lufs=None)])
    assert not result.ok and "could not be measured" in result.issues[0]


def test_single_segment_is_trivially_consistent():
    assert check_consistency([seg()]).ok


def test_real_files_matching_pass_and_mismatched_fail(tmp_path):
    a = media_helpers.make_video(tmp_path / "a.mp4", 3)
    b = media_helpers.make_video(tmp_path / "b.mp4", 3)
    assert run_consistency_checks([a, b]).ok

    quiet = media_helpers.make_video(tmp_path / "quiet.mp4", 3, volume=0.1)
    big = media_helpers.make_video(tmp_path / "big.mp4", 3, size="640x480")
    result = run_consistency_checks([a, quiet, big])
    assert not result.ok
    assert any("Loudness differs" in i for i in result.issues)
    assert any("640x480" in i for i in result.issues)
