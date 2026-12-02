from hub.feedback import FeedbackStore
import pytest


def test_add_and_stats(tmp_path):
    store = FeedbackStore(tmp_path / "fb.json")
    store.add("b1", "approved")
    store.add("b2", "rejected", "too salesy")
    store.add("b3", "revise", "shorten the hook")
    stats = store.stats()
    assert stats["total"] == 3
    assert stats["approved"] == 1
    assert stats["rejected"] == 1
    assert stats["revise"] == 1
    assert stats["approval_rate"] == pytest.approx(0.333, abs=0.001)


def test_stats_empty_has_no_rate():
    assert FeedbackStore().stats()["approval_rate"] is None


def test_invalid_decision_rejected():
    with pytest.raises(ValueError):
        FeedbackStore().add("b1", "maybe")


def test_lessons_recent_distinct_and_exclude_approved(tmp_path):
    store = FeedbackStore(tmp_path / "fb.json")
    store.add("b1", "rejected", "Too salesy")
    store.add("b2", "approved", "great")
    store.add("b3", "revise", "too salesy")  # duplicate, case-insensitive
    store.add("b4", "revise", "Open with the customer problem")
    assert store.lessons() == ["Open with the customer problem", "too salesy"]
    assert store.lessons(limit=1) == ["Open with the customer problem"]


def test_persistence_roundtrip(tmp_path):
    path = tmp_path / "sub" / "fb.json"
    FeedbackStore(path).add("b1", "rejected", "no jargon")
    reloaded = FeedbackStore(path)
    assert reloaded.lessons() == ["no jargon"]


def test_corrupt_file_is_set_aside(tmp_path):
    path = tmp_path / "fb.json"
    path.write_text("{not json", encoding="utf-8")
    store = FeedbackStore(path)
    assert store.stats()["total"] == 0
    assert (tmp_path / "fb.corrupt.json").exists()
    store.add("b1", "approved")
    assert FeedbackStore(path).stats()["total"] == 1
