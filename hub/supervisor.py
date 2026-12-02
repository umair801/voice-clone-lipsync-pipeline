"""
Supervisor: coordinates the brief agent, long-form video and forecasting.

LangGraph supervisor pattern. The supervisor node decides the next step; each
worker node does one job and returns to the supervisor:

    supervisor --> brief_worker | video_worker | forecast_worker --> supervisor
    supervisor --> END   (finished, failed, or waiting for a human)

Design decisions, stated plainly:

* Routing is a deterministic policy, not a model call. The plan for a run is
  a fixed order (brief, brief review, video, video review, forecast, forecast
  review) filtered to what was requested. That makes every run auditable and
  keeps spend predictable. The language model is used inside the brief agent
  only.
* Human review is a hard gate. Every output creates an approval item and the
  run stops there. A video is never generated from a brief nobody approved,
  and nothing is dispatched to a connector as approved before a person says so.
* The graph is not held open while waiting. It ends at the gate and is invoked
  again after a decision (`execute` is idempotent): finished steps are never
  re-run, so a resume cannot trigger a second paid video generation.
* A failed step is never retried automatically. A person calls `retry_step`.
* One executor per run (claim/release), so two resumes cannot double-run it.
* Every worker records measured duration, quality results and usage to the
  metrics store, including failures.
"""
from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypedDict

from langgraph.graph import END, StateGraph

from agents.longform import run_longform
from agents.tools.elevenlabs_tts import ScriptVoiceError, synthesize_script
from core.brief import CreativeBrief
from core.logging import get_logger

from .approvals import ApprovalItem, ApprovalQueue
from .brief_agent import BriefRequest, run_brief_agent
from .connectors import ConnectorRegistry
from .feedback import FeedbackStore
from .forecast_job import ForecastJobError, run_forecast_job
from .llm import LLMClient, MeteredLLM
from .metrics import MetricsStore
from .storage import read_json, write_json_atomic

logger = get_logger(__name__)

PLAN_ORDER = ["brief", "brief_review", "video", "video_review", "forecast", "forecast_review"]
WORKERS = {"brief": "brief_worker", "video": "video_worker", "forecast": "forecast_worker"}
RUN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_LOG = 60

VideoRunner = Callable[..., dict]
ScriptReader = Callable[[str, Path], Path]


class HubError(Exception):
    """A request the supervisor cannot accept. The message is safe to show the user."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _log(run: dict, message: str) -> None:
    run["log"].append({"at": _now(), "message": message})
    del run["log"][:-MAX_LOG]


# --------------------------------------------------------------------------
# Run storage
# --------------------------------------------------------------------------
class RunStore:
    def __init__(self, directory: Path | str | None = None) -> None:
        self._dir = Path(directory) if directory else None
        self._lock = threading.Lock()
        self._runs: dict[str, dict] = {}
        self._executing: set[str] = set()
        if self._dir and self._dir.exists():
            for f in self._dir.glob("*.json"):
                if f.name.endswith(".corrupt.json") or not RUN_ID_RE.match(f.stem):
                    continue
                data = read_json(f, None)
                if isinstance(data, dict) and data.get("run_id") == f.stem:
                    self._runs[f.stem] = data

    def _write(self, run: dict) -> None:
        if self._dir:
            write_json_atomic(self._dir / f"{run['run_id']}.json", run)

    def create(self, run: dict) -> dict:
        with self._lock:
            self._runs[run["run_id"]] = copy.deepcopy(run)
            self._write(run)
        return run

    def get(self, run_id: str) -> dict | None:
        with self._lock:
            run = self._runs.get(run_id)
            return copy.deepcopy(run) if run else None

    def save(self, run: dict) -> None:
        run["updated_at"] = _now()
        with self._lock:
            self._runs[run["run_id"]] = copy.deepcopy(run)
            self._write(run)

    def list(self, limit: int = 50) -> list[dict]:
        with self._lock:
            runs = [copy.deepcopy(r) for r in self._runs.values()]
        runs.sort(key=lambda r: r["created_at"], reverse=True)
        return runs[:limit]

    def claim(self, run_id: str) -> bool:
        with self._lock:
            if run_id in self._executing:
                return False
            self._executing.add(run_id)
            return True

    def release(self, run_id: str) -> None:
        with self._lock:
            self._executing.discard(run_id)

    def recover_interrupted(self) -> int:
        """After a restart, a run that was mid-step cannot still be running. Mark it failed so it can be retried on purpose."""
        n = 0
        for run in self.list(limit=10_000):
            if run["status"] != "running":
                continue
            for step in run["steps"].values():
                if step["status"] == "running":
                    step["status"] = "failed"
                    step["error"] = "Interrupted by a server restart. Retry the step to run it again."
            run["status"] = "failed"
            run["error"] = "Interrupted by a server restart."
            _log(run, "recovered after restart: marked failed")
            self.save(run)
            n += 1
        return n


# --------------------------------------------------------------------------
# Supervisor
# --------------------------------------------------------------------------
class _State(TypedDict, total=False):
    run: dict
    next: str


def _default_video_runner(**kwargs) -> dict:
    return run_longform(**kwargs)


def _blank_step() -> dict:
    return {"status": "pending", "started_at": None, "finished_at": None, "duration_s": None, "result": None, "error": None}


class Supervisor:
    def __init__(
        self,
        runs: RunStore,
        approvals: ApprovalQueue,
        metrics: MetricsStore,
        connectors: ConnectorRegistry,
        feedback: FeedbackStore,
        llm_factory: Callable[[], LLMClient],
        video_runner: VideoRunner | None = None,
        http_get: Callable[..., Any] | None = None,
        script_reader: ScriptReader | None = None,
    ) -> None:
        self.runs, self.approvals, self.metrics = runs, approvals, metrics
        self.connectors, self.feedback = connectors, feedback
        self._llm_factory = llm_factory
        self._video_runner = video_runner or _default_video_runner
        self._script_reader = script_reader or (lambda text, out: synthesize_script(text, out))
        self._http_get = http_get
        self._graph = self._build_graph()

    # ------------------------------------------------------------ creating
    def create_run(self, request: dict, run_id: str | None = None) -> dict:
        if run_id is not None and not RUN_ID_RE.match(run_id):
            raise HubError("run_id must be a UUID.")
        brief, video, forecast = request.get("brief"), request.get("video"), request.get("forecast")
        if not (brief or video or forecast):
            raise HubError("A run needs at least one of: brief, video, forecast.")
        brief_from = request.get("brief_from_run")
        if brief and brief_from:
            raise HubError("Give either a brief request or brief_from_run, not both.")
        if brief_from:
            if not video:
                raise HubError("brief_from_run only applies to a video run.")
            self.approved_brief_from(brief_from)  # raises HubError if unusable
        if video:
            if bool(video.get("script_voice")) == bool(video.get("audio_path")):
                raise HubError("A video run needs either a recorded read or script_voice, not both and not neither.")
            if video.get("script_voice") and not (brief or brief_from):
                raise HubError("script_voice reads a brief's script aloud, so it needs a brief or an approved brief_from_run.")
        if brief:
            try:
                BriefRequest(**brief)
            except Exception as exc:  # pydantic ValidationError
                raise HubError(f"Invalid brief request: {exc}") from exc

        present = {"brief": bool(brief), "video": bool(video), "forecast": bool(forecast)}
        plan = [s for s in PLAN_ORDER if present[s.removesuffix("_review")]]
        kinds = [k for k, v in present.items() if v]
        run = {
            "run_id": run_id or str(uuid.uuid4()), "created_at": _now(), "updated_at": _now(),
            "kind": kinds[0] if len(kinds) == 1 else "pipeline",
            "status": "queued", "error": None, "synthetic": bool((forecast or {}).get("use_sample")),
            "request": request, "plan": plan, "steps": {s: _blank_step() for s in plan},
            "log": [], "completion_dispatched": False,
        }
        _log(run, f"run created: {' -> '.join(plan)}")
        return self.runs.create(run)

    def approved_brief_from(self, run_id: str) -> CreativeBrief:
        """The brief from an earlier run, only if a person approved it."""
        if not RUN_ID_RE.match(run_id or ""):
            raise HubError("brief_from_run is not a valid run id.")
        src = self.runs.get(run_id)
        if src is None or "brief" not in src["steps"]:
            raise HubError("brief_from_run does not name a run with a brief.")
        if src["steps"]["brief_review"]["status"] != "done":
            raise HubError("That brief has not been approved yet.")
        result = src["steps"]["brief"]["result"] or {}
        if not result.get("brief"):
            raise HubError("That run has no brief.")
        return CreativeBrief(**result["brief"])

    # ----------------------------------------------------------- executing
    def execute(self, run_id: str) -> None:
        """Advance a run until it finishes, fails or reaches a human gate. Safe to call repeatedly."""
        if not self.runs.claim(run_id):
            logger.info("run %s is already executing, skipping", run_id)
            return
        try:
            run = self.runs.get(run_id)
            if run is None:
                return
            try:
                final = self._graph.invoke({"run": run, "next": ""})
                run = final["run"]
            except Exception as exc:  # noqa: BLE001 - a background run must never die silently
                logger.error("run %s crashed: %s", run_id, exc)
                run = self.runs.get(run_id) or run
                run["status"], run["error"] = "failed", f"Unexpected error: {exc}"
                for step in run["steps"].values():
                    if step["status"] == "running":
                        step["status"], step["error"] = "failed", f"Unexpected error: {exc}"
            self._finish(run)
        finally:
            self.runs.release(run_id)

    resume = execute

    def retry_step(self, run_id: str, step: str) -> dict:
        run = self.runs.get(run_id)
        if run is None:
            raise HubError("No such run.")
        if step not in run["steps"] or step.endswith("_review"):
            raise HubError("Only a work step can be retried.")
        if run["steps"][step]["status"] != "failed":
            raise HubError("Only a failed step can be retried.")
        run["steps"][step] = _blank_step()
        run["status"], run["error"], run["completion_dispatched"] = "queued", None, False
        _log(run, f"retry requested for step '{step}'")
        self.runs.save(run)
        return run

    def _finish(self, run: dict) -> None:
        if run["status"] in ("completed", "failed") and not run.get("completion_dispatched"):
            run["completion_dispatched"] = True
            self.runs.save(run)
            event = "run.completed" if run["status"] == "completed" else "run.failed"
            self.connectors.dispatch(
                event, {"title": f"Run {run['run_id'][:8]} {run['status']}", "kind": run["kind"], "error": run["error"]},
                run_id=run["run_id"],
            )
        else:
            self.runs.save(run)
        self._notify_pending_approvals(run)

    def _notify_pending_approvals(self, run: dict) -> None:
        """Tell connectors a person is needed, once per approval item. Saved first, so a retry cannot notify twice."""
        if run["status"] != "awaiting_approval":
            return
        for name in run["plan"]:
            step = run["steps"][name]
            if not name.endswith("_review") or step["status"] != "awaiting_approval":
                continue
            item_id = (step.get("result") or {}).get("approval_id")
            notified = run.setdefault("notified_approvals", [])
            item = self.approvals.get(item_id) if item_id else None
            if item is None or item.status != "pending" or item_id in notified:
                continue
            notified.append(item_id)
            self.runs.save(run)
            self.connectors.dispatch(
                "approval.requested",
                {"title": f"Approval needed: {item.title}", "kind": item.kind, "approval_id": item_id, "summary": item.summary},
                run_id=run["run_id"],
            )

    # ------------------------------------------------------------ approval
    def decide(self, item_id: str, decision: str, comment: str = "", reviewer: str = "") -> ApprovalItem:
        """Record a human decision, its metrics and feedback memory. Fast; call `follow_up` afterwards."""
        item = self.approvals.decide(item_id, decision, comment, reviewer)
        created = datetime.fromisoformat(item.created_at)
        latency = (datetime.now(timezone.utc) - created).total_seconds()
        self.metrics.record_review(item.run_id, item.kind, decision, latency, item.synthetic)
        if item.kind == "brief":
            self.feedback.add(item.run_id, decision, comment)
        return item

    def follow_up(self, item_id: str) -> None:
        """Tell connectors about the decision, then continue the run. Slow (network); run in the background."""
        item = self.approvals.get(item_id)
        if item is None or item.status == "pending":
            return
        self.connectors.dispatch(
            f"{item.kind}.{item.status}",
            {"title": item.title, "comment": item.comment, "reviewer": item.reviewer, "summary": item.summary},
            run_id=item.run_id,
        )
        self.execute(item.run_id)

    # --------------------------------------------------------------- graph
    def _build_graph(self):
        g = StateGraph(_State)
        g.add_node("supervisor", self._supervisor_node)
        g.add_node("brief_worker", self._brief_worker)
        g.add_node("video_worker", self._video_worker)
        g.add_node("forecast_worker", self._forecast_worker)
        g.set_entry_point("supervisor")
        g.add_conditional_edges(
            "supervisor", lambda s: s["next"],
            {"brief_worker": "brief_worker", "video_worker": "video_worker", "forecast_worker": "forecast_worker", END: END},
        )
        for w in ("brief_worker", "video_worker", "forecast_worker"):
            g.add_edge(w, "supervisor")
        return g.compile()

    def _supervisor_node(self, state: _State) -> dict:
        run = copy.deepcopy(state["run"])
        nxt = self._route(run)
        self.runs.save(run)
        return {"run": run, "next": nxt}

    def _route(self, run: dict) -> str:
        for name in run["plan"]:
            step = run["steps"][name]
            if step["status"] == "done":
                continue
            if step["status"] == "failed":
                run["status"] = "failed"
                run["error"] = run["error"] or f"Step '{name}' failed: {step['error']}"
                return END
            if step["status"] in ("rejected", "revise"):
                run["status"] = "needs_changes"
                return END
            if name.endswith("_review"):
                outcome = self._review_gate(run, name)
                if outcome == "approved":
                    continue
                run["status"] = "awaiting_approval" if outcome == "pending" else "needs_changes"
                return END
            run["status"] = "running"
            return WORKERS[name]
        run["status"], run["error"] = "completed", None
        return END

    def _review_gate(self, run: dict, name: str) -> str:
        work = name.removesuffix("_review")
        step = run["steps"][name]
        item = self.approvals.find(run["run_id"], name)
        if item is None:
            title, summary = self._approval_content(run, work)
            item = self.approvals.create(run["run_id"], name, work, title, summary, synthetic=run["synthetic"])
            _log(run, f"{work} is waiting for human approval")
        if item.status == "pending":
            step["status"] = "awaiting_approval"
            step["result"] = {"approval_id": item.id}
            return "pending"
        step["result"] = {"approval_id": item.id, "decision": item.status, "comment": item.comment, "reviewer": item.reviewer}
        step["finished_at"] = item.decided_at
        if item.status == "approved":
            step["status"] = "done"
            _log(run, f"{work} approved")
            return "approved"
        step["status"] = item.status  # rejected | revise
        _log(run, f"{work} {item.status}: {item.comment}")
        return item.status

    def _approval_content(self, run: dict, work: str) -> tuple[str, dict]:
        result = run["steps"][work]["result"] or {}
        if work == "brief":
            brief = result.get("brief") or {}
            script = brief.get("script", "")
            return brief.get("title") or "Creative brief", {
                "key_message": brief.get("key_message"), "cta": brief.get("cta"),
                "script_words": len(script.split()), "script_preview": script[:500],
                "issues": result.get("issues", []), "sources": brief.get("sources", []),
                "attempts": result.get("attempts"), "evidence_count": len(result.get("evidence", [])),
            }
        if work == "video":
            align = result.get("alignment") or {}
            cons = result.get("consistency") or {}
            return f"Final video for run {run['run_id'][:8]}", {
                "pipeline_status": result.get("status"), "segments": len(result.get("segments", [])),
                "output_url": f"/hub/runs/{run['run_id']}/output",
                "alignment_status": align.get("status") or "skipped", "wer": align.get("wer"),
                "coverage": align.get("coverage"), "consistency_ok": cons.get("ok") if cons else None,
                "consistency_issues": cons.get("issues", []) if cons else [],
                "checks_skipped": result.get("checks_skipped", []), "reasons": result.get("error"),
            }
        demand = result.get("demand") or {}
        fin = result.get("finance") or {}
        projection = (fin.get("cash_projection") or {}).get("summary") or {}
        return "Forecast and receivables report", {
            "data_source": result.get("data_source"),
            "claims": [{"sku": r["sku"], "claim": r["claim"]} for r in demand.get("skus", [])],
            "skus_beating_naive": (demand.get("portfolio") or {}).get("n_beating_naive"),
            "late_risk_beats_base_rate": (fin.get("late_risk_evaluation") or {}).get("beats_base_rate"),
            "lowest_projected_balance": projection.get("lowest_closing_balance"),
            "first_week_below_zero": projection.get("first_week_below_zero"),
            "caveats": (demand.get("caveats") or []) + (fin.get("caveats") or []),
        }

    # ------------------------------------------------------------- workers
    def _run_step(self, state: _State, name: str, work: Callable[[dict], tuple[str, dict | None, str | None, dict, dict]], workflow: str) -> dict:
        """
        Shared worker shell. `work(run)` returns (metric_status, result, error, quality, usage).
        Exceptions become a failed step; the failure is still recorded as a real run.
        """
        run = copy.deepcopy(state["run"])
        step = run["steps"][name]
        step.update(status="running", started_at=_now(), error=None)
        _log(run, f"{name} started")
        self.runs.save(run)
        t0 = time.perf_counter()
        try:
            metric_status, result, error, quality, usage = work(run)
        except (HubError, ForecastJobError) as exc:
            metric_status, result, error, quality, usage = "failed", None, str(exc), {}, {}
        except Exception as exc:  # noqa: BLE001
            logger.exception("step %s crashed", name)
            metric_status, result, error, quality, usage = "failed", None, f"Unexpected error: {exc}", {}, {}
        duration = time.perf_counter() - t0
        step.update(
            status="failed" if metric_status == "failed" else "done",
            finished_at=_now(), duration_s=round(duration, 2), result=result, error=error,
        )
        _log(run, f"{name} {step['status']} in {duration:.1f}s" + (f": {error}" if error else ""))
        self.metrics.record_step(run["run_id"], workflow, metric_status, duration, quality, usage, run["synthetic"])
        self.runs.save(run)
        return {"run": run}

    def _brief_worker(self, state: _State) -> dict:
        def work(run: dict):
            llm = MeteredLLM(self._llm_factory())
            result = run_brief_agent(BriefRequest(**run["request"]["brief"]), llm, self.feedback, http_get=self._http_get)
            quality = {
                "first_pass": result.status == "ready_for_review" and result.attempts == 1,
                "attempts": result.attempts, "issues": len(result.issues),
            }
            usage = llm.usage_snapshot()
            if result.status == "failed":
                return "failed", None, result.error, quality, usage
            return result.status, result.model_dump(), None, quality, usage

        return self._run_step(state, "brief", work, "brief")

    def _video_worker(self, state: _State) -> dict:
        def work(run: dict):
            req = run["request"]["video"]
            if "brief" in run["steps"]:
                brief_dict = (run["steps"]["brief"]["result"] or {}).get("brief")
                brief = CreativeBrief(**brief_dict) if brief_dict else None
            elif run["request"].get("brief_from_run"):
                brief = self.approved_brief_from(run["request"]["brief_from_run"])
            else:
                brief = None
            audio_path, usage_extra = req.get("audio_path"), {}
            if req.get("script_voice"):
                if brief is None:
                    raise HubError("There is no brief script to read aloud.")
                try:
                    audio_path = str(self._script_reader(brief.script, Path(req["output_dir"]) / "script_read.mp3"))
                except ScriptVoiceError as exc:
                    return "failed", None, str(exc), {}, {}
                usage_extra["tts_characters"] = len(brief.script)
            final = self._video_runner(
                job_id=run["run_id"], source_audio_path=audio_path, reference_video_path=req["video_path"],
                output_dir=req["output_dir"], brief=brief,
                max_segment_seconds=req.get("max_segment_seconds"), min_segment_seconds=req.get("min_segment_seconds"),
                lipsync_model=req.get("lipsync_model") or "lipsync-2",
            )
            segments = final.get("segments", [])
            align, cons = final.get("alignment") or {}, final.get("consistency")
            quality = {
                "alignment_status": align.get("status") or "skipped", "wer": align.get("wer"),
                "consistency_ok": cons.get("ok") if cons else None,
                "checks_skipped": len(final.get("checks_skipped", [])),
                "segments": len(segments), "segments_needing_review": sum(1 for s in segments if s["status"] == "needs_review"),
            }
            usage = {"lipsync_generations": len(segments), **usage_extra}  # every submitted segment, including a failed one
            result = {
                "status": final["status"], "error": final.get("error"), "error_stage": final.get("error_stage"),
                "final_output_path": final.get("final_output_path"), "plan_notes": final.get("plan_notes", []),
                "segments": [{k: s.get(k) for k in ("index", "start_s", "end_s", "status", "error")} for s in segments],
                "consistency": cons, "alignment": final.get("alignment"), "checks_skipped": final.get("checks_skipped", []),
                "brief_used": brief is not None, "voice_source": "script_read" if req.get("script_voice") else "recorded_read",
            }
            if final["status"] == "failed":
                return "failed", result, final.get("error"), quality, usage
            return final["status"], result, None, quality, usage

        return self._run_step(state, "video", work, "video")

    def _forecast_worker(self, state: _State) -> dict:
        def work(run: dict):
            result = run_forecast_job(run["request"]["forecast"])
            run["synthetic"] = run["synthetic"] or result["synthetic"]
            demand, fin = result.get("demand") or {}, result.get("finance") or {}
            pf = demand.get("portfolio") or {}
            lr = fin.get("late_risk_evaluation") or {}
            quality = {
                "n_validated": pf.get("n_validated"), "n_beating_naive": pf.get("n_beating_naive"),
                "pooled_improvement_pct": pf.get("pooled_improvement_pct"),
                "late_risk_beats_base": lr.get("beats_base_rate") if lr.get("evaluated") else None,
            }
            return "completed", result, None, quality, {}

        return self._run_step(state, "forecast", work, "forecast")
