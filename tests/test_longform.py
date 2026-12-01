import media_helpers
from agents.longform import (
    boundaries_from_cuts,
    detect_silences,
    plan_cut_points,
    probe_duration,
    run_longform,
)
from core.brief import CreativeBrief

SCRIPT = "alpha beta gamma delta epsilon zeta eta theta"


def test_cuts_prefer_silence_midpoints():
    cuts, notes = plan_cut_points(16.0, [(5.0, 6.0), (11.0, 12.0)], max_len=8, min_len=3)
    assert cuts == [5.5, 11.5]
    assert notes == []


def test_hard_cut_when_no_silence_and_noted():
    cuts, notes = plan_cut_points(20.0, [], max_len=8, min_len=3)
    assert cuts == [8.0, 16.0]
    assert len(notes) == 2


def test_no_tiny_final_segment():
    cuts, _ = plan_cut_points(20.5, [], max_len=20, min_len=3)
    segments = boundaries_from_cuts(20.5, cuts)
    assert all(end - start >= 3 for start, end in segments)


def test_short_read_needs_no_cuts():
    assert plan_cut_points(6.0, [], max_len=8, min_len=3) == ([], [])


def build_inputs(tmp_path):
    audio = media_helpers.make_audio(
        tmp_path / "read.mp3", [("tone", 5), ("silence", 1), ("tone", 5), ("silence", 1), ("tone", 4)]
    )
    ref = media_helpers.make_video(tmp_path / "ref.mp4", 6)  # shorter than the read: forces looping
    return audio, ref


def test_silence_detection_finds_both_gaps(tmp_path):
    audio, _ = build_inputs(tmp_path)
    silences = detect_silences(audio)
    assert len(silences) == 2
    assert abs(silences[0][0] - 5.0) < 0.3 and abs(silences[1][0] - 11.0) < 0.3


def test_full_longform_run_stitches_three_segments_and_passes_checks(tmp_path):
    audio, ref = build_inputs(tmp_path)
    calls: list[str] = []
    brief = CreativeBrief(title="t", script=SCRIPT, required_phrases=["epsilon zeta"])
    final = run_longform(
        "job1", str(audio), str(ref), str(tmp_path / "out"), brief=brief,
        max_segment_seconds=8, min_segment_seconds=3,
        run_segment=media_helpers.make_fake_runner(calls),
        transcriber=lambda _: SCRIPT,
    )
    assert final["status"] == "completed", final["error"]
    assert len(final["segments"]) == 3 and len(calls) == 3
    assert final["consistency"]["ok"]
    assert final["alignment"]["status"] == "passed"
    assert final["checks_skipped"] == []
    assert abs(probe_duration(final["final_output_path"]) - 16.0) < 0.6


def test_failed_segment_stops_before_more_paid_generations(tmp_path):
    audio, ref = build_inputs(tmp_path)
    calls: list[str] = []
    final = run_longform(
        "job2", str(audio), str(ref), str(tmp_path / "out"),
        max_segment_seconds=8, min_segment_seconds=3,
        run_segment=media_helpers.make_fake_runner(calls, fail_index=1),
    )
    assert final["status"] == "failed"
    assert final["error_stage"] == "segment_1"
    assert len(calls) == 2, "segment 2 must never be submitted after segment 1 failed"
    assert final["final_output_path"] is None


def test_segment_needing_review_marks_job_needs_review(tmp_path):
    audio, ref = build_inputs(tmp_path)
    final = run_longform(
        "job3", str(audio), str(ref), str(tmp_path / "out"),
        max_segment_seconds=8, min_segment_seconds=3,
        run_segment=media_helpers.make_fake_runner([], review_index=0),
    )
    assert final["status"] == "needs_review"
    assert "segment 0 needs review" in final["error"]
    assert final["final_output_path"]


def test_misaligned_transcript_routes_to_review(tmp_path):
    audio, ref = build_inputs(tmp_path)
    brief = CreativeBrief(title="t", script=SCRIPT, required_phrases=["theta"])
    final = run_longform(
        "job4", str(audio), str(ref), str(tmp_path / "out"), brief=brief,
        max_segment_seconds=8, min_segment_seconds=3,
        run_segment=media_helpers.make_fake_runner([]),
        transcriber=lambda _: "alpha beta gamma",
    )
    assert final["status"] == "needs_review"
    assert final["alignment"]["status"] == "failed"


def test_no_brief_records_skipped_check(tmp_path):
    audio, ref = build_inputs(tmp_path)
    final = run_longform(
        "job5", str(audio), str(ref), str(tmp_path / "out"),
        max_segment_seconds=8, min_segment_seconds=3,
        run_segment=media_helpers.make_fake_runner([]),
    )
    assert final["status"] == "completed"
    assert final["checks_skipped"] == ["brief_alignment (no brief supplied)"]


def test_short_read_runs_as_single_segment(tmp_path):
    audio = media_helpers.make_audio(tmp_path / "short.mp3", [("tone", 5)])
    ref = media_helpers.make_video(tmp_path / "ref.mp4", 6)
    calls: list[str] = []
    final = run_longform(
        "job6", str(audio), str(ref), str(tmp_path / "out"),
        max_segment_seconds=20, run_segment=media_helpers.make_fake_runner(calls),
    )
    assert final["status"] == "completed" and len(calls) == 1
