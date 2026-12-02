"""Approval queue, storage helpers and ROI metrics (numbers checked by hand)."""
import json

import pytest

from hub.approvals import AlreadyDecided, ApprovalNotFound, ApprovalQueue
from hub.metrics import MetricsStore, compute_roi
from hub.storage import read_json, write_json_atomic


# ------------------------------------------------------------------ storage
def test_write_then_read_roundtrip(tmp_path):
    p = tmp_path / "a" / "x.json"
    write_json_atomic(p, {"k": [1, 2]})
    assert read_json(p, None) == {"k": [1, 2]}
    assert not list(p.parent.glob("*.tmp"))


def test_read_missing_returns_default(tmp_path):
    assert read_json(tmp_path / "nope.json", {"d": 1}) == {"d": 1}


def test_corrupt_file_is_set_aside_not_lost(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{not json", encoding="utf-8")
    assert read_json(p, []) == []
    assert (tmp_path / "x.corrupt.json").exists()
    assert not p.exists()


# ---------------------------------------------------------------- approvals
def test_create_is_idempotent_per_run_and_step():
    q = ApprovalQueue()
    a = q.create("r1", "brief_review", "brief", "Brief", {"x": 1})
    b = q.create("r1", "brief_review", "brief", "Brief again")
    assert a.id == b.id and len(q.list()) == 1
    assert q.pending_count() == 1


def test_create_rejects_unknown_kind():
    with pytest.raises(ValueError):
        ApprovalQueue().create("r", "s", "nonsense", "t")


def test_decide_approve_then_second_decision_conflicts():
    q = ApprovalQueue()
    it = q.create("r1", "video_review", "video", "Video")
    done = q.decide(it.id, "approved", "", " Umair ")
    assert done.status == "approved" and done.reviewer == "Umair" and done.decided_at
    assert q.pending_count() == 0
    with pytest.raises(AlreadyDecided):
        q.decide(it.id, "rejected", "changed my mind")


@pytest.mark.parametrize("decision", ["rejected", "revise"])
def test_reject_and_revise_need_a_comment(decision):
    q = ApprovalQueue()
    it = q.create("r1", "s", "brief", "t")
    with pytest.raises(ValueError):
        q.decide(it.id, decision, "   ")
    assert q.get(it.id).status == "pending"
    assert q.decide(it.id, decision, "tone is off").comment == "tone is off"


def test_decide_unknown_item_and_bad_decision():
    q = ApprovalQueue()
    with pytest.raises(ApprovalNotFound):
        q.decide("nope", "approved")
    it = q.create("r", "s", "brief", "t")
    with pytest.raises(ValueError):
        q.decide(it.id, "maybe")


def test_queue_persists_across_restart(tmp_path):
    p = tmp_path / "approvals.json"
    q = ApprovalQueue(p)
    it = q.create("r1", "s", "forecast", "Forecast", synthetic=True)
    q.decide(it.id, "approved")
    again = ApprovalQueue(p)
    got = again.get(it.id)
    assert got.status == "approved" and got.synthetic is True


def test_list_filters():
    q = ApprovalQueue()
    a = q.create("r1", "s1", "brief", "a")
    q.create("r2", "s1", "brief", "b")
    q.decide(a.id, "approved")
    assert len(q.list(status="pending")) == 1
    assert len(q.list(run_id="r1")) == 1


# ------------------------------------------------------------------ metrics
def _step(run, wf, status="completed", dur=10.0, quality=None, usage=None, synthetic=False):
    return {"type": "step", "run_id": run, "workflow": wf, "status": status, "duration_s": dur,
            "quality": quality or {}, "usage": usage or {}, "synthetic": synthetic}


def _review(run, wf, decision, latency=60.0, synthetic=False):
    return {"type": "review", "run_id": run, "workflow": wf, "decision": decision,
            "latency_s": latency, "synthetic": synthetic}


def test_empty_summary_has_no_invented_numbers():
    roi = compute_roi([], {}, {})
    for wf in ("brief", "video", "forecast"):
        w = roi["workflows"][wf]
        assert w["runs"] == 0 and w["completed_rate"] is None and w["avg_duration_s"] is None
        assert w["time_saved"]["estimated_minutes"] is None
    assert roi["workflows"]["video"]["cost"]["amount_usd"] is None


def test_rates_and_durations_by_hand():
    ev = [
        _step("a", "brief", "completed", 10), _step("b", "brief", "completed", 20),
        _step("c", "brief", "failed", 30), _step("d", "brief", "needs_review", 40),
    ]
    b = compute_roi(ev, {}, {})["workflows"]["brief"]
    assert (b["runs"], b["completed"], b["failed"], b["needs_review"]) == (4, 2, 1, 1)
    assert b["completed_rate"] == 0.5 and b["delivered_rate"] == 0.75
    assert b["avg_duration_s"] == 25 and b["total_duration_s"] == 100


def test_review_stats_and_time_saved_from_baseline():
    ev = [_step("a", "brief"), _step("b", "brief"), _step("c", "brief"),
          _review("a", "brief", "approved", 30), _review("b", "brief", "approved", 90),
          _review("c", "brief", "rejected", 60)]
    base = {"brief": {"manual_minutes": 120, "review_minutes": 20}}
    b = compute_roi(ev, base, {})["workflows"]["brief"]
    assert b["reviews"]["approved"] == 2 and b["reviews"]["rejected"] == 1
    assert b["reviews"]["approval_rate"] == pytest.approx(2 / 3)
    assert b["reviews"]["avg_review_latency_s"] == 60
    ts = b["time_saved"]
    assert ts["estimated_minutes"] == 200  # 2 approved x (120 - 20)
    assert ts["basis"] == "operator_assumption"


def test_time_saved_needs_baseline_and_an_approval():
    ev = [_step("a", "brief"), _review("a", "brief", "rejected")]
    assert compute_roi(ev, {}, {})["workflows"]["brief"]["time_saved"]["reason"] == "no baseline entered"
    base = {"brief": {"manual_minutes": 60, "review_minutes": 10}}
    t = compute_roi(ev, base, {})["workflows"]["brief"]["time_saved"]
    assert t["estimated_minutes"] is None and t["reason"] == "no approved outputs yet"


def test_brief_cost_only_when_prices_and_tokens_known():
    usage = {"llm_calls": 2, "llm_input_tokens": 1_000_000, "llm_output_tokens": 500_000}
    ev = [_step("a", "brief", usage=usage), _review("a", "brief", "approved")]
    prices = {"llm_input_per_mtok_usd": 3.0, "llm_output_per_mtok_usd": 15.0}
    cost = compute_roi(ev, {}, prices)["workflows"]["brief"]["cost"]
    assert cost["amount_usd"] == pytest.approx(3.0 + 7.5)
    assert cost["per_approved_output_usd"] == pytest.approx(10.5)
    no_price = compute_roi(ev, {}, {})["workflows"]["brief"]["cost"]
    assert no_price["amount_usd"] is None and "not configured" in no_price["reason"]


def test_brief_cost_unknown_when_tokens_not_reported():
    usage = {"llm_calls": 2, "llm_input_tokens": None, "llm_output_tokens": None}
    ev = [_step("a", "brief", usage=usage)]
    prices = {"llm_input_per_mtok_usd": 3.0, "llm_output_per_mtok_usd": 15.0}
    cost = compute_roi(ev, {}, prices)["workflows"]["brief"]["cost"]
    assert cost["amount_usd"] is None and "token counts" in cost["reason"]


def test_video_cost_counts_generations_and_lists_what_is_excluded():
    ev = [_step("a", "video", usage={"lipsync_generations": 4}),
          _step("b", "video", usage={"lipsync_generations": 6})]
    cost = compute_roi(ev, {}, {"lipsync_per_generation_usd": 0.5})["workflows"]["video"]["cost"]
    assert cost["amount_usd"] == pytest.approx(5.0)
    assert any("voice conversion" in x for x in cost["excluded"])


def test_video_quality_counts_skipped_checks_honestly():
    ev = [
        _step("a", "video", quality={"alignment_status": "passed", "wer": 0.1, "segments": 3, "checks_skipped": 1}),
        _step("b", "video", quality={"alignment_status": "failed", "wer": 0.3, "segments": 2, "segments_needing_review": 2}),
        _step("c", "video", quality={"alignment_status": "skipped", "segments": 1}),
    ]
    q = compute_roi(ev, {}, {})["workflows"]["video"]["quality"]
    assert q["alignment_pass_rate"] == 0.5 and q["alignment_runs_checked"] == 2
    assert q["alignment_runs_skipped"] == 1
    assert q["avg_wer"] == pytest.approx(0.2)
    assert q["segments_total"] == 6 and q["segments_needing_review"] == 2 and q["checks_skipped_total"] == 1


def test_synthetic_runs_excluded_by_default_and_flagged_when_included():
    ev = [_step("real", "forecast"), _step("fake", "forecast", synthetic=True),
          _review("fake", "forecast", "approved", synthetic=True)]
    base = {"forecast": {"manual_minutes": 90, "review_minutes": 10}}
    default = compute_roi(ev, base, {})
    assert default["workflows"]["forecast"]["runs"] == 1
    assert default["excluded_synthetic_runs"] == 1
    assert default["workflows"]["forecast"]["time_saved"]["estimated_minutes"] is None
    inc = compute_roi(ev, base, {}, include_synthetic=True)
    assert inc["workflows"]["forecast"]["runs"] == 2
    assert any("Do not quote" in n for n in inc["notes"])


def test_forecast_cost_is_compute_only():
    cost = compute_roi([_step("a", "forecast")], {}, {})["workflows"]["forecast"]["cost"]
    assert cost["amount_usd"] == 0.0 and cost["included"] == ["compute only, no paid API calls"]


def test_store_records_persists_and_validates(tmp_path):
    p = tmp_path / "m.json"
    m = MetricsStore(p)
    m.record_step("r1", "brief", "completed", 12.34567)
    m.record_review("r1", "brief", "approved", 45.04)
    m.set_baselines({"brief": {"manual_minutes": 100, "review_minutes": 10}})
    again = MetricsStore(p)
    assert len(again.events()) == 2 and again.events()[0]["duration_s"] == 12.346
    assert again.baselines()["brief"]["manual_minutes"] == 100.0
    assert again.summary()["workflows"]["brief"]["time_saved"]["estimated_minutes"] == 90


@pytest.mark.parametrize("bad", [
    {"nope": {"manual_minutes": 1, "review_minutes": 1}},
    {"brief": {"manual_minutes": -1, "review_minutes": 1}},
    {"brief": {"manual_minutes": 1}},
    {"brief": {"manual_minutes": True, "review_minutes": 1}},
])
def test_baselines_are_validated(bad):
    with pytest.raises(ValueError):
        MetricsStore().set_baselines(bad)


def test_unknown_workflow_rejected():
    with pytest.raises(ValueError):
        MetricsStore().record_step("r", "dance", "completed", 1)
