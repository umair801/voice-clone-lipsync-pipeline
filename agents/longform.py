"""
Long-form orchestration: a script longer than one lipsync generation allows.

The base pipeline (agents/orchestrator.py) turns one audio read plus one
reference clip into one lipsynced clip, limited by the lipsync provider's
per-generation cap. This graph splits a longer read into segments, runs
each through the base pipeline, stitches the results, then runs the two
checks a single clip does not need:

    plan_segments -> process_segments -> stitch -> consistency -> alignment -> deliver

Design decisions, stated plainly:
- Cuts land on silences (ffmpeg silencedetect) so a segment never ends
  mid-word. If no silence exists in a window the planner hard-cuts at the
  cap and records that in the plan notes.
- A failed segment stops the job at once. Later segments are not
  submitted, because each one is a paid generation that could not be used.
- A segment that needs review does NOT stop the job, but the final status
  is "needs_review" and the segment list says which one and why.
- If the reference footage is shorter than the segment, it is looped.
  Looped footage can show a visible repeat; the operator should record
  reference footage at least as long as the longest segment.
- Segments are conformed (same size, frame rate, sample rate) and loudness
  normalised at stitch time. The consistency check reports the RAW
  differences first, so a bad mismatch is flagged, not hidden by the fix.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable, TypedDict

from langgraph.graph import END, StateGraph

from agents.tools.brief_alignment import run_brief_alignment
from agents.tools.consistency_checks import (
    ConsistencyCheckError,
    probe_media,
    run_consistency_checks,
)
from core.brief import CreativeBrief
from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)


class LongformError(Exception):
    """A long-form step (split, stitch, probe) could not run."""


# ------------------------------------------------------------ pure planning

def plan_cut_points(
    total: float,
    silences: list[tuple[float, float]],
    max_len: float,
    min_len: float,
) -> tuple[list[float], list[str]]:
    """
    Choose cut times so every segment is at most max_len and at least
    min_len, preferring the middle of a silence. Returns (cuts, notes).
    """
    notes: list[str] = []
    cuts: list[float] = []
    start = 0.0
    while total - start > max_len:
        low = start + min_len
        high = min(start + max_len, total - min_len)
        candidates = [
            (s + e) / 2.0 for s, e in silences if low <= (s + e) / 2.0 <= high
        ]
        if candidates:
            cut = max(candidates)
        else:
            cut = high
            notes.append(f"No silence between {low:.1f}s and {high:.1f}s, hard cut at {cut:.1f}s.")
        cuts.append(round(cut, 3))
        start = cut
    return cuts, notes


def boundaries_from_cuts(total: float, cuts: list[float]) -> list[tuple[float, float]]:
    points = [0.0, *cuts, total]
    return [(points[i], points[i + 1]) for i in range(len(points) - 1)]


# ------------------------------------------------------------- ffmpeg steps

def _run(cmd: list[str], what: str, timeout: int = 600) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise LongformError(f"{what} failed: {exc}") from exc
    if result.returncode != 0:
        raise LongformError(f"{what} failed: {result.stderr.strip()[-500:]}")
    return result


def probe_duration(path: str | Path) -> float:
    result = _run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        f"ffprobe on {path}",
        timeout=60,
    )
    try:
        return float(result.stdout.strip())
    except ValueError as exc:
        raise LongformError(f"Could not read duration of {path}") from exc


def detect_silences(audio_path: str | Path, noise_db: float = -35.0, min_dur: float = 0.3) -> list[tuple[float, float]]:
    total = probe_duration(audio_path)
    result = _run(
        [
            "ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path),
            "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}", "-f", "null", "-",
        ],
        f"silencedetect on {audio_path}",
    )
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", result.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", result.stderr)]
    silences: list[tuple[float, float]] = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else total
        silences.append((max(s, 0.0), e))
    return silences


def split_audio(src: str | Path, start: float, end: float, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            "ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
            "-i", str(src), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(dst),
        ],
        f"audio split {start:.1f}-{end:.1f}s",
    )
    return dst


def cut_reference_window(ref: str | Path, ref_duration: float, offset: float, length: float, dst: Path) -> Path:
    """
    Cut `length` seconds of reference footage starting at `offset` (wrapped
    into the clip). The input is looped, so a window longer than the clip
    repeats it rather than failing.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    start = offset % ref_duration if ref_duration > 0 else 0.0
    _run(
        [
            "ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(ref),
            "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", str(dst),
        ],
        f"reference window {start:.1f}s+{length:.1f}s",
    )
    return dst


def stitch_segments(segment_paths: list[str], dst: Path) -> Path:
    """
    Concatenate segments into one clip. Every segment is conformed to the
    first segment's size and frame rate and to 48 kHz audio, and loudness
    is normalised per segment so the joins do not step in volume.
    """
    if not segment_paths:
        raise LongformError("No segments to stitch")
    first = probe_media(segment_paths[0])
    width, height = first.width, first.height
    fps = round(first.fps) if first.fps else 25
    dst.parent.mkdir(parents=True, exist_ok=True)

    inputs: list[str] = []
    chains: list[str] = []
    for i, path in enumerate(segment_paths):
        inputs += ["-i", path]
        chains.append(
            f"[{i}:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[v{i}]"
        )
        chains.append(f"[{i}:a]aresample=48000,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000[a{i}]")
    joined = "".join(f"[v{i}][a{i}]" for i in range(len(segment_paths)))
    graph = ";".join(chains) + f";{joined}concat=n={len(segment_paths)}:v=1:a=1[v][a]"
    _run(
        [
            "ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", graph,
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
            str(dst),
        ],
        "stitch",
        timeout=1800,
    )
    return dst


# ------------------------------------------------------------------ graph

class LongformState(TypedDict):
    job_id: str
    source_audio_path: str
    reference_video_path: str
    output_dir: str
    brief: dict | None
    max_segment_seconds: float
    min_segment_seconds: float
    lipsync_model: str

    boundaries: list[tuple[float, float]]
    plan_notes: list[str]
    segments: list[dict]
    final_output_path: str | None
    consistency: dict | None
    alignment: dict | None
    checks_skipped: list[str]

    # queued -> planned -> segments_done -> stitched -> consistency_done
    # -> alignment_done -> completed | needs_review ; or failed at any stage
    status: str
    error: str | None
    error_stage: str | None


SegmentRunner = Callable[..., dict]
Transcriber = Callable[[str | Path], str]


def _default_runner() -> SegmentRunner:
    from agents.orchestrator import run_pipeline  # lazy: pulls in provider SDKs

    return run_pipeline


def build_longform_graph(
    run_segment: SegmentRunner | None = None,
    transcriber: Transcriber | None = None,
):
    def plan_node(state: LongformState) -> LongformState:
        try:
            total = probe_duration(state["source_audio_path"])
            if total <= state["max_segment_seconds"]:
                cuts, notes = [], ["Read fits in one segment."]
            else:
                silences = detect_silences(state["source_audio_path"])
                cuts, notes = plan_cut_points(
                    total, silences, state["max_segment_seconds"], state["min_segment_seconds"]
                )
        except LongformError as exc:
            return {**state, "status": "failed", "error": str(exc), "error_stage": "plan_segments"}
        boundaries = boundaries_from_cuts(total, cuts)
        logger.info("[%s] long-form plan: %d segments over %.1fs", state["job_id"], len(boundaries), total)
        return {**state, "boundaries": boundaries, "plan_notes": notes, "status": "planned"}

    def segments_node(state: LongformState) -> LongformState:
        if state["status"] == "failed":
            return state
        runner = run_segment or _default_runner()
        out_dir = Path(state["output_dir"])
        try:
            ref_duration = probe_duration(state["reference_video_path"])
        except LongformError as exc:
            return {**state, "status": "failed", "error": str(exc), "error_stage": "segments"}

        results: list[dict] = []
        for i, (start, end) in enumerate(state["boundaries"]):
            seg_dir = out_dir / f"segment_{i:02d}"
            try:
                audio = split_audio(state["source_audio_path"], start, end, seg_dir / "audio.mp3")
                video = cut_reference_window(
                    state["reference_video_path"], ref_duration, start, end - start, seg_dir / "reference.mp4"
                )
            except LongformError as exc:
                return {
                    **state, "segments": results, "status": "failed",
                    "error": str(exc), "error_stage": f"segment_{i}_prepare",
                }
            final = runner(
                job_id=f"{state['job_id']}_seg{i:02d}",
                source_audio_path=str(audio),
                reference_video_path=str(video),
                output_dir=str(seg_dir),
                lipsync_model=state["lipsync_model"],
            )
            entry = {
                "index": i, "start_s": round(start, 2), "end_s": round(end, 2),
                "status": final["status"], "lipsync_output_path": final.get("lipsync_output_path"),
                "qa": final.get("qa"), "error": final.get("error"),
            }
            results.append(entry)
            if final["status"] == "failed":
                logger.error("[%s] segment %d failed, stopping before further paid generations", state["job_id"], i)
                return {
                    **state, "segments": results, "status": "failed",
                    "error": f"Segment {i} failed: {final.get('error')}", "error_stage": f"segment_{i}",
                }
        return {**state, "segments": results, "status": "segments_done"}

    def stitch_node(state: LongformState) -> LongformState:
        if state["status"] == "failed":
            return state
        final_path = Path(state["output_dir"]) / f"{state['job_id']}_longform.mp4"
        try:
            stitch_segments([s["lipsync_output_path"] for s in state["segments"]], final_path)
        except (LongformError, ConsistencyCheckError) as exc:
            return {**state, "status": "failed", "error": str(exc), "error_stage": "stitch"}
        return {**state, "final_output_path": str(final_path), "status": "stitched"}

    def consistency_node(state: LongformState) -> LongformState:
        if state["status"] == "failed":
            return state
        try:
            result = run_consistency_checks([s["lipsync_output_path"] for s in state["segments"]])
        except ConsistencyCheckError as exc:
            return {**state, "status": "failed", "error": str(exc), "error_stage": "consistency"}
        return {**state, "consistency": result.to_dict(), "status": "consistency_done"}

    def alignment_node(state: LongformState) -> LongformState:
        if state["status"] == "failed":
            return state
        skipped = list(state["checks_skipped"])
        if not state.get("brief"):
            skipped.append("brief_alignment (no brief supplied)")
            return {**state, "alignment": None, "checks_skipped": skipped, "status": "alignment_done"}
        brief = CreativeBrief(**state["brief"])
        kwargs = {"transcriber": transcriber} if transcriber else {}
        result = run_brief_alignment(state["final_output_path"], brief, **kwargs)
        if result.status == "skipped":
            skipped.append("brief_alignment (no transcription key)")
        return {**state, "alignment": result.to_dict(), "checks_skipped": skipped, "status": "alignment_done"}

    def deliver_node(state: LongformState) -> LongformState:
        if state["status"] == "failed":
            return state
        reasons: list[str] = []
        for seg in state["segments"]:
            if seg["status"] == "needs_review":
                reasons.append(f"segment {seg['index']} needs review")
        if state.get("consistency") and not state["consistency"]["ok"]:
            reasons.append("segments are inconsistent")
        if state.get("alignment") and state["alignment"]["status"] in ("failed", "error"):
            reasons.append(f"brief alignment {state['alignment']['status']}")
        status = "needs_review" if reasons else "completed"
        logger.info("[%s] long-form finished: %s %s", state["job_id"], status, reasons)
        return {**state, "status": status, "error": "; ".join(reasons) or None}

    builder = StateGraph(LongformState)
    builder.add_node("plan_segments", plan_node)
    builder.add_node("process_segments", segments_node)
    builder.add_node("stitch", stitch_node)
    builder.add_node("consistency", consistency_node)
    builder.add_node("alignment", alignment_node)
    builder.add_node("deliver", deliver_node)
    builder.set_entry_point("plan_segments")
    builder.add_edge("plan_segments", "process_segments")
    builder.add_edge("process_segments", "stitch")
    builder.add_edge("stitch", "consistency")
    builder.add_edge("consistency", "alignment")
    builder.add_edge("alignment", "deliver")
    builder.add_edge("deliver", END)
    return builder.compile()


def run_longform(
    job_id: str,
    source_audio_path: str,
    reference_video_path: str,
    output_dir: str,
    brief: CreativeBrief | None = None,
    lipsync_model: str = "lipsync-2",
    max_segment_seconds: float | None = None,
    min_segment_seconds: float | None = None,
    run_segment: SegmentRunner | None = None,
    transcriber: Transcriber | None = None,
) -> LongformState:
    graph = build_longform_graph(run_segment=run_segment, transcriber=transcriber)
    initial: LongformState = {
        "job_id": job_id,
        "source_audio_path": source_audio_path,
        "reference_video_path": reference_video_path,
        "output_dir": output_dir,
        "brief": brief.model_dump() if brief else None,
        "max_segment_seconds": max_segment_seconds or settings.longform_max_segment_seconds,
        "min_segment_seconds": min_segment_seconds or settings.longform_min_segment_seconds,
        "lipsync_model": lipsync_model,
        "boundaries": [],
        "plan_notes": [],
        "segments": [],
        "final_output_path": None,
        "consistency": None,
        "alignment": None,
        "checks_skipped": [],
        "status": "queued",
        "error": None,
        "error_stage": None,
    }
    return graph.invoke(initial)
