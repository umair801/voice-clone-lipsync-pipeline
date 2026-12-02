"""Supervisor: gates, resume idempotence, failure, retry, restart recovery."""
import threading

import pytest

from hub.services import build_services
from hub.supervisor import HubError, RunStore
from tests.hub_helpers import BRIEF_REQ, RUN_ID, Hooks, make_hub

VIDEO = {"audio_path": "/x/a.wav", "video_path": "/x/v.mp4", "output_dir": "/x/out"}


def new_run(hub, **request):
    return hub.supervisor.create_run(request)["run_id"]


def approve(hub, run_id, step, decision="approved", comment=""):
    item = hub.approvals.find(run_id, step)
    hub.supervisor.decide(item.id, decision, comment, "Umair")
    hub.supervisor.follow_up(item.id)


# ------------------------------------------------------------- creation
def test_create_run_validation(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    s = hub.supervisor
    with pytest.raises(HubError, match="at least one"):
        s.create_run({})
    with pytest.raises(HubError, match="UUID"):
        s.create_run({"brief": BRIEF_REQ}, run_id="../etc/passwd")
    with pytest.raises(HubError, match="Invalid brief"):
        s.create_run({"brief": {"goal": "x"}})
    with pytest.raises(HubError, match="not both"):
        s.create_run({"brief": BRIEF_REQ, "video": VIDEO, "brief_from_run": RUN_ID})
    with pytest.raises(HubError, match="only applies to a video"):
        s.create_run({"brief_from_run": RUN_ID, "forecast": {"use_sample": True}})


def test_plan_follows_fixed_order_and_what_was_requested(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    full = hub.supervisor.create_run({"forecast": {"use_sample": True}, "video": VIDEO, "brief": BRIEF_REQ})
    assert full["plan"] == ["brief", "brief_review", "video", "video_review", "forecast", "forecast_review"]
    assert full["kind"] == "pipeline" and full["synthetic"] is True
    only = hub.supervisor.create_run({"video": VIDEO})
    assert only["plan"] == ["video", "video_review"] and only["kind"] == "video"


# ------------------------------------------------------------ the gates
def test_brief_run_stops_at_human_gate_and_is_idempotent(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "awaiting_approval" and hooks.brief_calls == 1
    items = hub.approvals.list(run_id=rid)
    assert len(items) == 1 and items[0].status == "pending" and items[0].kind == "brief"
    assert items[0].summary["script_words"] == 5
    for _ in range(3):  # repeated resumes while waiting must not redo work or add items
        hub.supervisor.execute(rid)
    assert hooks.brief_calls == 1 and len(hub.approvals.list(run_id=rid)) == 1
    assert "run.completed" not in hooks.events()


def test_approval_completes_run_and_dispatches_events_once(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    monkeypatch.setattr("hub.connectors.is_public_url", lambda u: True)
    hub.connectors.add("crm", "https://example.com/h")
    rid = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(rid)
    approve(hub, rid, "brief_review")
    run = hub.runs.get(rid)
    assert run["status"] == "completed" and run["error"] is None
    assert hooks.events().count("brief.approved") == 1
    # a duplicate follow-up (e.g. a retried request) must not re-run work or re-announce completion
    hub.supervisor.follow_up(hub.approvals.find(rid, "brief_review").id)
    hub.supervisor.execute(rid)
    assert hooks.brief_calls == 1
    assert hooks.events().count("run.completed") == 1


def test_video_never_starts_before_the_brief_is_approved(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ, video=VIDEO)
    hub.supervisor.execute(rid)
    hub.supervisor.execute(rid)
    assert hooks.video_calls == [] and hub.runs.get(rid)["status"] == "awaiting_approval"
    approve(hub, rid, "brief_review")
    assert len(hooks.video_calls) == 1
    call = hooks.video_calls[0]
    assert call["brief"].title == "Spring launch" and call["job_id"] == rid
    assert hub.runs.get(rid)["status"] == "awaiting_approval"  # now at the video gate


def test_resume_never_triggers_a_second_paid_generation(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, video=VIDEO)
    hub.supervisor.execute(rid)
    for _ in range(4):
        hub.supervisor.execute(rid)
        hub.supervisor.resume(rid)
    assert len(hooks.video_calls) == 1
    approve(hub, rid, "video_review")
    hub.supervisor.execute(rid)
    assert len(hooks.video_calls) == 1 and hub.runs.get(rid)["status"] == "completed"


def test_rejection_stops_the_pipeline_and_feeds_memory(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ, video=VIDEO)
    hub.supervisor.execute(rid)
    approve(hub, rid, "brief_review", "rejected", "claims are too bold")
    run = hub.runs.get(rid)
    assert run["status"] == "needs_changes" and hooks.video_calls == []
    assert hub.feedback.stats()["total"] == 1
    hub.supervisor.execute(rid)
    assert hub.runs.get(rid)["status"] == "needs_changes" and hooks.video_calls == []


def test_revise_decision_also_halts(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ, video=VIDEO)
    hub.supervisor.execute(rid)
    approve(hub, rid, "brief_review", "revise", "shorter script")
    assert hub.runs.get(rid)["status"] == "needs_changes" and hooks.video_calls == []


def test_reject_without_comment_is_refused_and_leaves_item_pending(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(rid)
    item = hub.approvals.find(rid, "brief_review")
    with pytest.raises(ValueError):
        hub.supervisor.decide(item.id, "rejected", "")
    assert hub.approvals.get(item.id).status == "pending"
    assert hub.metrics.events()[-1]["type"] == "step"  # no review event was recorded


# ----------------------------------------------------- failure and retry
def test_failed_brief_fails_run_is_recorded_and_not_retried_automatically(tmp_path, monkeypatch):
    hooks = Hooks(); hooks.brief_status = "failed"; hooks.brief_error = "model unavailable"
    hub, _ = make_hub(tmp_path, monkeypatch, hooks)
    monkeypatch.setattr("hub.connectors.is_public_url", lambda u: True)
    hub.connectors.add("crm", "https://example.com/h", events=["run.failed", "run.completed"])
    rid = new_run(hub, brief=BRIEF_REQ, video=VIDEO)
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "failed" and "model unavailable" in run["error"]
    hub.supervisor.execute(rid)
    hub.supervisor.execute(rid)
    assert hooks.brief_calls == 1 and hooks.video_calls == []
    ev = [e for e in hub.metrics.events() if e["type"] == "step"]
    assert len(ev) == 1 and ev[0]["status"] == "failed"
    assert hooks.events() == ["run.failed"]  # announced once, never as completed


def test_retry_step_only_for_failed_work_steps(tmp_path, monkeypatch):
    hooks = Hooks(); hooks.brief_status = "failed"
    hub, _ = make_hub(tmp_path, monkeypatch, hooks)
    rid = new_run(hub, brief=BRIEF_REQ)
    with pytest.raises(HubError, match="failed step"):
        hub.supervisor.retry_step(rid, "brief")  # not failed yet
    hub.supervisor.execute(rid)
    with pytest.raises(HubError, match="work step"):
        hub.supervisor.retry_step(rid, "brief_review")
    with pytest.raises(HubError, match="work step"):
        hub.supervisor.retry_step(rid, "video")
    with pytest.raises(HubError, match="No such run"):
        hub.supervisor.retry_step(RUN_ID, "brief")
    hooks.brief_status = "ready_for_review"
    run = hub.supervisor.retry_step(rid, "brief")
    assert run["status"] == "queued" and run["steps"]["brief"]["status"] == "pending"
    hub.supervisor.execute(rid)
    assert hooks.brief_calls == 2 and hub.runs.get(rid)["status"] == "awaiting_approval"


def test_unexpected_exception_becomes_a_failed_step_not_a_crash(tmp_path, monkeypatch):
    hooks = Hooks(); hooks.raise_in_brief = RuntimeError("kaboom")
    hub, _ = make_hub(tmp_path, monkeypatch, hooks)
    rid = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "failed" and "kaboom" in run["steps"]["brief"]["error"]
    assert hub.metrics.events()[0]["status"] == "failed"


def test_failed_video_counts_generations_already_spent(tmp_path, monkeypatch):
    hooks = Hooks(); hooks.video_status = "failed"; hooks.video_error = "segment 2 rejected"; hooks.segments = 2
    hub, _ = make_hub(tmp_path, monkeypatch, hooks)
    rid = new_run(hub, video=VIDEO)
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "failed"
    ev = hub.metrics.events()[0]
    assert ev["status"] == "failed" and ev["usage"]["lipsync_generations"] == 2


def test_only_one_executor_per_run(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ)
    assert hub.runs.claim(rid) is True
    hub.supervisor.execute(rid)  # someone else holds the claim: must do nothing
    assert hooks.brief_calls == 0
    hub.runs.release(rid)
    hub.supervisor.execute(rid)
    assert hooks.brief_calls == 1


def test_concurrent_executes_run_the_step_once(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, video=VIDEO)
    threads = [threading.Thread(target=hub.supervisor.execute, args=(rid,)) for _ in range(6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    hub.supervisor.execute(rid)
    assert len(hooks.video_calls) == 1


# ------------------------------------------------------------ restart
def test_restart_marks_midstep_runs_failed_not_silently_running(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, video=VIDEO)
    run = hub.runs.get(rid)
    run["status"] = "running"; run["steps"]["video"]["status"] = "running"
    hub.runs.save(run)
    fresh = RunStore(tmp_path / "runs")  # a new process reading the same files
    assert fresh.get(rid)["status"] == "running"
    assert fresh.recover_interrupted() == 1
    after = fresh.get(rid)
    assert after["status"] == "failed" and after["steps"]["video"]["status"] == "failed"
    assert "restart" in after["error"]
    assert fresh.recover_interrupted() == 0


def test_build_services_recovers_on_startup(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, video=VIDEO)
    run = hub.runs.get(rid); run["status"] = "running"; hub.runs.save(run)
    again = build_services(tmp_path)
    assert again.runs.get(rid)["status"] == "failed"


def test_pending_approval_survives_restart_and_run_resumes(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ, video=VIDEO)
    hub.supervisor.execute(rid)
    hub2, hooks2 = make_hub(tmp_path, monkeypatch)  # fresh process, same data dir
    item = hub2.approvals.find(rid, "brief_review")
    assert item is not None and item.status == "pending"
    hub2.supervisor.decide(item.id, "approved", "", "Umair")
    hub2.supervisor.follow_up(item.id)
    assert len(hooks2.video_calls) == 1 and hooks2.brief_calls == 0


# -------------------------------------------------------- brief reuse
def test_video_can_reuse_only_an_approved_brief(tmp_path, monkeypatch):
    hub, hooks = make_hub(tmp_path, monkeypatch)
    src = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(src)
    with pytest.raises(HubError, match="not been approved"):
        hub.supervisor.create_run({"video": VIDEO, "brief_from_run": src})
    approve(hub, src, "brief_review")
    rid = hub.supervisor.create_run({"video": VIDEO, "brief_from_run": src})["run_id"]
    hub.supervisor.execute(rid)
    assert hooks.video_calls[0]["brief"].title == "Spring launch"
    with pytest.raises(HubError):
        hub.supervisor.approved_brief_from("not-a-uuid")
    with pytest.raises(HubError, match="does not name"):
        hub.supervisor.approved_brief_from(RUN_ID)


def test_rejected_brief_cannot_be_reused(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    src = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(src)
    approve(hub, src, "brief_review", "rejected", "no")
    with pytest.raises(HubError, match="not been approved"):
        hub.supervisor.approved_brief_from(src)


# ---------------------------------------------------------- forecast
def test_forecast_run_is_synthetic_flagged_and_excluded_from_roi(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, forecast={"use_sample": True})
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "awaiting_approval" and run["synthetic"] is True
    item = hub.approvals.find(rid, "forecast_review")
    assert item.synthetic is True and item.summary["data_source"] == "synthetic"
    assert any(c["claim"] for c in item.summary["claims"])
    approve(hub, rid, "forecast_review")
    assert hub.runs.get(rid)["status"] == "completed"
    assert hub.metrics.summary(hub.prices())["workflows"]["forecast"]["runs"] == 0
    assert hub.metrics.summary(hub.prices(), include_synthetic=True)["workflows"]["forecast"]["runs"] == 1


def test_bad_forecast_input_fails_with_a_readable_message(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, forecast={"use_sample": True, "horizon": 99})
    hub.supervisor.execute(rid)
    run = hub.runs.get(rid)
    assert run["status"] == "failed" and "horizon" in run["error"]


# ----------------------------------------------------------- metrics
def test_review_latency_and_step_metrics_are_recorded(tmp_path, monkeypatch):
    hub, _ = make_hub(tmp_path, monkeypatch)
    rid = new_run(hub, brief=BRIEF_REQ)
    hub.supervisor.execute(rid)
    approve(hub, rid, "brief_review")
    kinds = [(e["type"], e["workflow"]) for e in hub.metrics.events()]
    assert kinds == [("step", "brief"), ("review", "brief")]
    step = hub.metrics.events()[0]
    assert step["quality"]["first_pass"] is True and step["usage"]["llm_calls"] == 0
    assert step["usage"]["llm_input_tokens"] is None  # fake client reports no tokens: never guessed
