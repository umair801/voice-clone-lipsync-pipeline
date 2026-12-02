"""
ROI metrics recorded from real runs.

Two kinds of event are appended: a "step" event when a worker finishes (with
its measured wall-clock time, quality results and usage counts) and a
"review" event when a human decides on the output. Nothing is estimated at
record time.

What the summary may and may not say:
  * Durations, pass rates, approval rates, token counts and generation counts
    are measured.
  * Cost appears only for the lines that have a configured price AND a
    measured quantity. Missing prices give None with the reason, never a guess.
    Voice-conversion and transcription spend are not metered and are listed
    as excluded.
  * Time saved is not measured. It is computed only if the operator has
    entered a manual-effort baseline and a review-effort figure, it is labelled
    an operator assumption, and it counts approved outputs only.
  * Runs on synthetic data are excluded by default so demos cannot inflate
    the numbers.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from .storage import read_json, write_json_atomic

WORKFLOWS = ("brief", "video", "forecast")
OK_STATUSES = {"completed", "ready_for_review"}
MAX_EVENTS = 5000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _avg(values: list) -> float | None:
    vals = [v for v in values if v is not None]
    return float(mean(vals)) if vals else None


def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


class MetricsStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        data = read_json(self._path, {})
        self._events: list[dict] = list(data.get("events", [])) if isinstance(data, dict) else []
        self._baselines: dict = dict(data.get("baselines", {})) if isinstance(data, dict) else {}

    def _save(self) -> None:
        if self._path:
            write_json_atomic(self._path, {"events": self._events[-MAX_EVENTS:], "baselines": self._baselines})

    def record_step(self, run_id: str, workflow: str, status: str, duration_s: float,
                    quality: dict | None = None, usage: dict | None = None, synthetic: bool = False) -> dict:
        if workflow not in WORKFLOWS:
            raise ValueError(f"workflow must be one of {WORKFLOWS}")
        event = {
            "type": "step", "run_id": run_id, "workflow": workflow, "status": status,
            "duration_s": round(float(duration_s), 3), "quality": quality or {}, "usage": usage or {},
            "synthetic": bool(synthetic), "at": _now(),
        }
        with self._lock:
            self._events.append(event)
            self._save()
        return event

    def record_review(self, run_id: str, workflow: str, decision: str, latency_s: float, synthetic: bool = False) -> dict:
        if workflow not in WORKFLOWS:
            raise ValueError(f"workflow must be one of {WORKFLOWS}")
        event = {
            "type": "review", "run_id": run_id, "workflow": workflow, "decision": decision,
            "latency_s": round(float(latency_s), 1), "synthetic": bool(synthetic), "at": _now(),
        }
        with self._lock:
            self._events.append(event)
            self._save()
        return event

    def events(self) -> list[dict]:
        with self._lock:
            return list(self._events)

    # ---- operator baselines (assumptions, labelled as such in the summary)
    def baselines(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._baselines.items()}

    def set_baselines(self, baselines: dict) -> dict:
        clean: dict = {}
        for wf, row in baselines.items():
            if wf not in WORKFLOWS:
                raise ValueError(f"unknown workflow '{wf}', choose from {WORKFLOWS}")
            manual, review = row.get("manual_minutes"), row.get("review_minutes")
            for name, v in (("manual_minutes", manual), ("review_minutes", review)):
                if not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0:
                    raise ValueError(f"{wf}.{name} must be a number >= 0")
            clean[wf] = {"manual_minutes": float(manual), "review_minutes": float(review)}
        with self._lock:
            self._baselines.update(clean)
            self._save()
            return {k: dict(v) for k, v in self._baselines.items()}

    def summary(self, prices: dict | None = None, include_synthetic: bool = False) -> dict:
        return compute_roi(self.events(), self.baselines(), prices or {}, include_synthetic)


# --------------------------------------------------------------------------
# Pure summary (tested by hand)
# --------------------------------------------------------------------------
def _quality(wf: str, steps: list[dict]) -> dict:
    qs = [e["quality"] for e in steps]
    if wf == "brief":
        first = [q["first_pass"] for q in qs if "first_pass" in q]
        return {
            "first_pass_rate": _rate(sum(1 for f in first if f), len(first)),
            "avg_attempts": _avg([q.get("attempts") for q in qs]),
        }
    if wf == "video":
        statuses = [q.get("alignment_status") for q in qs]
        passed, failed = statuses.count("passed"), statuses.count("failed")
        consistency = [q["consistency_ok"] for q in qs if q.get("consistency_ok") is not None]
        return {
            "alignment_pass_rate": _rate(passed, passed + failed),
            "alignment_runs_checked": passed + failed,
            "alignment_runs_skipped": sum(1 for s in statuses if s in (None, "skipped")),
            "avg_wer": _avg([q.get("wer") for q in qs]),
            "consistency_ok_rate": _rate(sum(1 for c in consistency if c), len(consistency)),
            "checks_skipped_total": sum(int(q.get("checks_skipped") or 0) for q in qs),
            "segments_total": sum(int(q.get("segments") or 0) for q in qs),
            "segments_needing_review": sum(int(q.get("segments_needing_review") or 0) for q in qs),
        }
    late = [q["late_risk_beats_base"] for q in qs if q.get("late_risk_beats_base") is not None]
    return {
        "skus_validated": sum(int(q.get("n_validated") or 0) for q in qs),
        "skus_beating_naive": sum(int(q.get("n_beating_naive") or 0) for q in qs),
        "avg_pooled_improvement_pct": _avg([q.get("pooled_improvement_pct") for q in qs]),
        "late_risk_beat_base_rate_runs": sum(1 for x in late if x),
        "late_risk_runs_evaluated": len(late),
    }


def _usage_totals(steps: list[dict]) -> dict:
    def total(key: str):
        vals = [e["usage"].get(key) for e in steps]
        known = [v for v in vals if v is not None]
        return (sum(known) if known and len(known) == len(vals) else None)

    return {
        "llm_calls": sum(int(e["usage"].get("llm_calls") or 0) for e in steps),
        "llm_input_tokens": total("llm_input_tokens") if steps else None,
        "llm_output_tokens": total("llm_output_tokens") if steps else None,
        "lipsync_generations": sum(int(e["usage"].get("lipsync_generations") or 0) for e in steps),
        "web_searches": sum(int(e["usage"].get("web_searches") or 0) for e in steps),
        "tts_characters": sum(int(e["usage"].get("tts_characters") or 0) for e in steps),
    }


def _cost(wf: str, usage: dict, prices: dict, approved: int) -> dict:
    included: list[str] = []
    excluded: list[str] = []
    amount: float | None = None
    reason: str | None = None
    if wf == "brief":
        p_in, p_out = prices.get("llm_input_per_mtok_usd"), prices.get("llm_output_per_mtok_usd")
        t_in, t_out = usage["llm_input_tokens"], usage["llm_output_tokens"]
        if usage["llm_calls"] == 0:
            reason = "no model calls recorded"
        elif p_in is None or p_out is None:
            reason = "model prices are not configured"
        elif t_in is None or t_out is None:
            reason = "token counts were not reported for every call"
        else:
            amount = t_in / 1e6 * p_in + t_out / 1e6 * p_out
            included.append("model tokens")
        excluded.append("web page fetches are not priced")
        searches, p_ws = usage["web_searches"], prices.get("web_search_per_1000_usd")
        if searches:
            if p_ws is None:
                excluded.append(f"{searches} web searches are not priced (WEB_SEARCH_PRICE_PER_1000_USD is not set)")
            elif amount is not None:
                amount += searches / 1000 * p_ws
                included.append("web searches")
    elif wf == "video":
        price = prices.get("lipsync_per_generation_usd")
        if usage["lipsync_generations"] == 0:
            reason = "no lipsync generations recorded"
        elif price is None:
            reason = "lipsync price per generation is not configured"
        else:
            amount = usage["lipsync_generations"] * price
            included.append("lipsync generations")
        excluded += ["voice conversion (ElevenLabs) is not metered", "transcription (Groq) is not metered"]
        if usage["tts_characters"]:
            excluded.append(f"{usage['tts_characters']} characters of script-to-speech are not priced")
    else:
        amount = 0.0
        included.append("compute only, no paid API calls")
    return {
        "amount_usd": amount,
        "per_approved_output_usd": (amount / approved) if amount is not None and approved else None,
        "included": included,
        "excluded": excluded,
        "reason": reason,
    }


def compute_roi(events: list[dict], baselines: dict, prices: dict, include_synthetic: bool = False) -> dict:
    excluded_runs = {e["run_id"] for e in events if e.get("synthetic")}
    if not include_synthetic:
        events = [e for e in events if not e.get("synthetic")]
    out: dict = {
        "include_synthetic": include_synthetic,
        "excluded_synthetic_runs": 0 if include_synthetic else len(excluded_runs),
        "workflows": {},
        "notes": [
            "Durations, pass rates, approvals, tokens and generation counts are measured from recorded runs.",
            "Time saved is an estimate from operator-entered baselines. It is not measured.",
            "Cost covers only lines with a configured price and a measured quantity.",
        ],
    }
    if include_synthetic and excluded_runs:
        out["notes"].append("Synthetic-data runs are included. Do not quote these numbers as results.")

    for wf in WORKFLOWS:
        steps = [e for e in events if e["type"] == "step" and e["workflow"] == wf]
        reviews = [e for e in events if e["type"] == "review" and e["workflow"] == wf]
        runs = len(steps)
        ok = sum(1 for e in steps if e["status"] in OK_STATUSES)
        needs = sum(1 for e in steps if e["status"] == "needs_review")
        failed = sum(1 for e in steps if e["status"] == "failed")
        counts = {d: sum(1 for r in reviews if r["decision"] == d) for d in ("approved", "rejected", "revise")}
        decided = sum(counts.values())
        usage = _usage_totals(steps)

        base = baselines.get(wf)
        if base and counts["approved"]:
            saved = counts["approved"] * (base["manual_minutes"] - base["review_minutes"])
            time_saved = {
                "estimated_minutes": saved,
                "basis": "operator_assumption",
                "manual_minutes_per_output": base["manual_minutes"],
                "review_minutes_per_output": base["review_minutes"],
                "approved_outputs": counts["approved"],
            }
        else:
            time_saved = {
                "estimated_minutes": None,
                "basis": None,
                "reason": "no baseline entered" if not base else "no approved outputs yet",
            }

        out["workflows"][wf] = {
            "runs": runs,
            "completed": ok,
            "needs_review": needs,
            "failed": failed,
            "completed_rate": _rate(ok, runs),
            "delivered_rate": _rate(ok + needs, runs),
            "avg_duration_s": _avg([e["duration_s"] for e in steps]),
            "total_duration_s": sum(e["duration_s"] for e in steps),
            "reviews": {
                **counts,
                "decided": decided,
                "approval_rate": _rate(counts["approved"], decided),
                "avg_review_latency_s": _avg([r["latency_s"] for r in reviews]),
            },
            "quality": _quality(wf, steps),
            "usage": usage,
            "cost": _cost(wf, usage, prices, counts["approved"]),
            "time_saved": time_saved,
        }
    return out
