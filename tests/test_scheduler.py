"""The incoming-folder watcher submits a matched pair once and moves the files aside."""
import core.job_runner as job_runner
from api import scheduler
from core.config import settings


def test_poll_runs_a_matched_pair_then_moves_files(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "incoming_dir", str(tmp_path))
    (tmp_path / "ad1_audio.wav").write_bytes(b"a")
    (tmp_path / "ad1_video.mp4").write_bytes(b"v")
    (tmp_path / "lonely_audio.wav").write_bytes(b"a")  # no partner: must be left alone
    calls = []
    monkeypatch.setattr(job_runner, "run_job", lambda job_id, a, v: calls.append((job_id, a, v)))
    scheduler.poll_incoming_folder()
    assert len(calls) == 1 and calls[0][1].endswith("ad1_audio.wav") and calls[0][2].endswith("ad1_video.mp4")
    assert (tmp_path / "processed" / "ad1_audio.wav").exists() and (tmp_path / "processed" / "ad1_video.mp4").exists()
    assert (tmp_path / "lonely_audio.wav").exists()
    scheduler.poll_incoming_folder()  # nothing new: no second submission
    assert len(calls) == 1


def test_files_are_moved_even_when_the_job_crashes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "incoming_dir", str(tmp_path))
    (tmp_path / "x_audio.mp3").write_bytes(b"a"); (tmp_path / "x_video.mov").write_bytes(b"v")

    def boom(*a):
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(job_runner, "run_job", boom)
    try:
        scheduler.poll_incoming_folder()
    except RuntimeError:
        pass
    assert (tmp_path / "processed" / "x_audio.mp3").exists() and not (tmp_path / "x_audio.mp3").exists()
