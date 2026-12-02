"""
Operations hub API.

    GET  /hub/status                       setup checklist and counts (no secrets)
    POST /hub/runs/brief                   market research -> structured creative brief
    POST /hub/runs/video                   long-form video, optionally from a brief (multipart)
    POST /hub/runs/forecast                demand forecast, inventory, receivables, cash (multipart)
    GET  /hub/runs, /hub/runs/{id}         run list and detail
    POST /hub/runs/{id}/retry              retry one failed step on purpose
    GET  /hub/runs/{id}/output             the finished video, for review
    GET  /hub/approvals                    human approval queue
    POST /hub/approvals/{id}/decision      approve, reject or ask for changes
    GET/POST/DELETE /hub/connectors        webhook connectors; POST .../{name}/test
    GET  /hub/deliveries                   connector delivery log
    GET  /hub/roi                          ROI summary from recorded runs
    GET/PUT /hub/roi/baselines             operator effort baselines (assumptions)
    GET  /hub/feedback                     reviewer feedback memory
    GET/POST/DELETE /hub/inbound-sources   sources allowed to start a brief run by webhook
    GET  /hub/inbound-events               what the inbound endpoint accepted or refused (no payloads)
    POST /hub/inbound/{source}             INBOUND WEBHOOK, signed with the source secret (not X-API-Key)

Access: every route needs X-API-Key equal to PIPELINE_API_KEY. If that key is
unset the hub is disabled (503), because these routes spend model and lipsync
credits. HUB_ALLOW_OPEN_ACCESS=true opens it for local development only.

Runs execute in the background. The request returns 202 at once; poll
GET /hub/runs/{id}. A run stops at each human gate and continues after the
decision is posted.
"""
from __future__ import annotations

import copy
import json
import secrets
import shutil
import threading
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, ValidationError

from core.config import settings
from core.job_runner import save_upload, validate_extensions
from core.logging import get_logger
from hub.approvals import AlreadyDecided, ApprovalNotFound
from hub.brief_agent import BriefRequest
from hub.connectors import ConnectorError
from hub.inbound import MAX_BODY_BYTES, InboundError
from hub.services import HubServices, build_services
from hub.supervisor import RUN_ID_RE, HubError

logger = get_logger(__name__)

_services: HubServices | None = None
_services_lock = threading.Lock()


def get_services() -> HubServices:
    global _services
    with _services_lock:
        if _services is None:
            _services = build_services()
        return _services


def require_hub_access(x_api_key: str | None = Header(default=None)) -> None:
    if settings.pipeline_api_key is None:
        if settings.hub_allow_open_access:
            return
        raise HTTPException(503, "The hub is disabled until PIPELINE_API_KEY is set on the server.")
    if x_api_key is None or not secrets.compare_digest(x_api_key.encode("utf-8"), settings.pipeline_api_key.encode("utf-8")):
        raise HTTPException(401, "Missing or invalid X-API-Key header")


router = APIRouter(prefix="/hub", dependencies=[Depends(require_hub_access)])
# The inbound webhook is signed per source instead of using X-API-Key, so outside apps never hold the hub key.
inbound_router = APIRouter(prefix="/hub/inbound")


# ----------------------------------------------------------------- models
class DecisionRequest(BaseModel):
    decision: Literal["approved", "rejected", "revise"]
    comment: str = Field(default="", max_length=2000)
    reviewer: str = Field(default="", max_length=80)


class RetryRequest(BaseModel):
    step: Literal["brief", "video", "forecast"]


class ConnectorCreate(BaseModel):
    name: str = Field(max_length=40)
    url: str = Field(max_length=500)
    kind: Literal["json", "slack"] = "json"
    events: list[str] = Field(default_factory=lambda: ["*"], max_length=20)
    secret: str | None = Field(default=None, max_length=200)


class InboundSourceCreate(BaseModel):
    name: str = Field(max_length=40)
    defaults: dict = Field(default_factory=dict)
    secret: str | None = Field(default=None, max_length=200)
    max_per_hour: int = Field(default=30, ge=1, le=1000)


class BaselineRow(BaseModel):
    manual_minutes: float = Field(ge=0, le=100_000)
    review_minutes: float = Field(ge=0, le=100_000)


class BaselinesRequest(BaseModel):
    baselines: dict[str, BaselineRow]


class StockRow(BaseModel):
    on_hand: float = Field(default=0, ge=0)
    on_order: float = Field(default=0, ge=0)


class InventoryParams(BaseModel):
    lead_time_periods: int = Field(ge=1, le=26)
    service_level: float = Field(gt=0.5, lt=1)
    order_cost: float = Field(gt=0)
    holding_cost_per_unit_year: float = Field(gt=0)
    stock: dict[str, StockRow] = Field(default_factory=dict)


# ---------------------------------------------------------------- helpers
def _public_run(run: dict) -> dict:
    """A run as the client may see it: no server file paths."""
    out = copy.deepcopy(run)
    req = out.get("request", {})
    for key, fields in (("video", ("audio_path", "video_path", "output_dir")), ("forecast", ("demand_path", "invoices_path", "payables_path"))):
        if isinstance(req.get(key), dict):
            for f in fields:
                req[key].pop(f, None)
    result = (out.get("steps", {}).get("video") or {}).get("result")
    if isinstance(result, dict):
        result["has_output"] = bool(result.pop("final_output_path", None))
    return out


def _summary(run: dict) -> dict:
    return {
        "run_id": run["run_id"], "kind": run["kind"], "status": run["status"], "synthetic": run["synthetic"],
        "created_at": run["created_at"], "updated_at": run["updated_at"], "error": run["error"],
        "steps": {k: v["status"] for k, v in run["steps"].items()},
        "origin": (run.get("request") or {}).get("origin"),
    }


def _valid_run_id(run_id: str) -> str:
    if not RUN_ID_RE.match(run_id):
        raise HTTPException(404, "No such run")
    return run_id


def _create(svc: HubServices, request: dict, run_id: str | None = None) -> dict:
    try:
        return svc.supervisor.create_run(request, run_id)
    except HubError as exc:
        raise HTTPException(400, str(exc)) from exc


def _accepted(background: BackgroundTasks, svc: HubServices, run: dict) -> dict:
    background.add_task(svc.supervisor.execute, run["run_id"])
    return {"run_id": run["run_id"], "status": run["status"]}


def _require_llm(svc: HubServices) -> None:
    if not svc.llm_configured():
        raise HTTPException(503, "ANTHROPIC_API_KEY is not set on the server, so briefs cannot be drafted.")


# ----------------------------------------------------------------- status
@router.get("/status")
def status(svc: HubServices = Depends(get_services)) -> dict:
    prices = svc.prices()
    return {
        "configured": {
            "brief_model": svc.llm_configured(),
            "transcription": bool(settings.groq_api_key),
            "lipsync": bool(settings.sync_labs_api_key),
            "voice_conversion": bool(settings.elevenlabs_api_key),
        },
        "longform_max_segment_seconds": settings.longform_max_segment_seconds,
        "prices_configured": {k: v is not None for k, v in prices.items()},
        "pending_approvals": svc.approvals.pending_count(),
        "runs": len(svc.runs.list(limit=10_000)),
        "connectors": len(svc.connectors.list()),
    }


# ------------------------------------------------------------------- runs
@router.post("/runs/brief", status_code=202)
def create_brief_run(request: BriefRequest, background: BackgroundTasks, svc: HubServices = Depends(get_services)) -> dict:
    _require_llm(svc)
    return _accepted(background, svc, _create(svc, {"brief": request.model_dump()}))


@router.post("/runs/video", status_code=202)
async def create_video_run(
    background: BackgroundTasks,
    source_audio: UploadFile | None = File(default=None, description="The recorded read (mp3/wav/m4a). Leave out with script_voice."),
    reference_video: UploadFile = File(..., description="Reference footage (mp4/mov)"),
    brief_run_id: str | None = Form(default=None, description="Use the approved brief from this earlier run"),
    brief_request: str | None = Form(default=None, description="JSON BriefRequest: run the brief agent first, then wait for approval"),
    script_voice: bool = Form(default=False, description="Read the approved brief's script aloud (synthetic read) instead of uploading a recording"),
    max_segment_seconds: float | None = Form(default=None),
    svc: HubServices = Depends(get_services),
) -> dict:
    has_audio = source_audio is not None and bool(source_audio.filename)
    if has_audio == script_voice:
        raise HTTPException(400, "Give either source_audio or script_voice=true, not both and not neither.")
    if script_voice and not (brief_run_id or brief_request):
        raise HTTPException(400, "script_voice reads a brief's script aloud, so give brief_run_id or brief_request.")
    audio_ext, video_ext = validate_extensions(source_audio.filename if has_audio else "script_read.mp3", reference_video.filename)
    if brief_run_id and brief_request:
        raise HTTPException(400, "Give either brief_run_id or brief_request, not both.")
    if max_segment_seconds is not None and not 2 <= max_segment_seconds <= 600:
        raise HTTPException(400, "max_segment_seconds must be between 2 and 600.")

    brief_dict = None
    if brief_request:
        _require_llm(svc)
        try:
            brief_dict = BriefRequest(**json.loads(brief_request)).model_dump()
        except (ValueError, TypeError, ValidationError) as exc:
            raise HTTPException(400, f"brief_request is not a valid brief request: {exc}") from exc
    if brief_run_id:
        try:
            svc.supervisor.approved_brief_from(brief_run_id)
        except HubError as exc:
            raise HTTPException(400, str(exc)) from exc

    run_id = str(uuid.uuid4())
    base = svc.files_dir / run_id
    try:
        audio = await run_in_threadpool(save_upload, source_audio, base / "input" / f"source_audio{audio_ext}") if has_audio else None
        video = await run_in_threadpool(save_upload, reference_video, base / "input" / f"reference_video{video_ext}")
    except HTTPException:
        shutil.rmtree(base, ignore_errors=True)
        raise
    request = {
        "brief": brief_dict, "brief_from_run": brief_run_id,
        "video": {
            "audio_path": str(audio) if audio else None, "script_voice": script_voice,
            "video_path": str(video), "output_dir": str(base / "out"), "max_segment_seconds": max_segment_seconds,
        },
    }
    try:
        run = _create(svc, request, run_id)
    except HTTPException:
        shutil.rmtree(base, ignore_errors=True)
        raise
    return _accepted(background, svc, run)


@router.post("/runs/forecast", status_code=202)
async def create_forecast_run(
    background: BackgroundTasks,
    demand_csv: UploadFile | None = File(default=None),
    invoices_csv: UploadFile | None = File(default=None),
    payables_csv: UploadFile | None = File(default=None),
    use_sample: bool = Form(default=False, description="Use the built-in SYNTHETIC data"),
    horizon: int = Form(default=8),
    season_length: int | None = Form(default=None),
    opening_balance: float | None = Form(default=None),
    as_of: str | None = Form(default=None),
    weeks: int = Form(default=8),
    inventory_json: str | None = Form(default=None),
    svc: HubServices = Depends(get_services),
) -> dict:
    uploads = {"demand_path": demand_csv, "invoices_path": invoices_csv, "payables_path": payables_csv}
    uploads = {k: v for k, v in uploads.items() if v is not None and v.filename}
    if not uploads and not use_sample:
        raise HTTPException(400, "Upload at least one CSV file or set use_sample to true.")
    for up in uploads.values():
        if Path(up.filename or "").suffix.lower() != ".csv":
            raise HTTPException(400, f"{up.filename!r} must be a .csv file")
    inventory = None
    if inventory_json:
        try:
            inventory = InventoryParams(**json.loads(inventory_json)).model_dump()
        except (ValueError, TypeError, ValidationError) as exc:
            raise HTTPException(400, f"inventory_json is not valid: {exc}") from exc

    run_id = str(uuid.uuid4())
    base = svc.files_dir / run_id / "input"
    params: dict = {
        "use_sample": use_sample, "horizon": horizon, "weeks": weeks, "season_length": season_length,
        "opening_balance": opening_balance, "as_of": as_of, "inventory": inventory,
    }
    try:
        for key, up in uploads.items():
            params[key] = str(await run_in_threadpool(save_upload, up, base / f"{key.removesuffix('_path')}.csv"))
    except HTTPException:
        shutil.rmtree(svc.files_dir / run_id, ignore_errors=True)
        raise
    try:
        run = _create(svc, {"forecast": params}, run_id)
    except HTTPException:
        shutil.rmtree(svc.files_dir / run_id, ignore_errors=True)
        raise
    return _accepted(background, svc, run)


@router.get("/runs")
def list_runs(limit: int = 30, svc: HubServices = Depends(get_services)) -> dict:
    return {"runs": [_summary(r) for r in svc.runs.list(limit=max(1, min(limit, 200)))]}


@router.get("/runs/{run_id}")
def get_run(run_id: str, svc: HubServices = Depends(get_services)) -> dict:
    run = svc.runs.get(_valid_run_id(run_id))
    if run is None:
        raise HTTPException(404, "No such run")
    return {**_public_run(run), "approvals": [a.to_dict() for a in svc.approvals.list(run_id=run_id)]}


@router.post("/runs/{run_id}/retry", status_code=202)
def retry_run(run_id: str, body: RetryRequest, background: BackgroundTasks, svc: HubServices = Depends(get_services)) -> dict:
    try:
        run = svc.supervisor.retry_step(_valid_run_id(run_id), body.step)
    except HubError as exc:
        raise HTTPException(409, str(exc)) from exc
    return _accepted(background, svc, run)


@router.get("/runs/{run_id}/output")
def run_output(run_id: str, svc: HubServices = Depends(get_services)) -> FileResponse:
    run = svc.runs.get(_valid_run_id(run_id))
    result = ((run or {}).get("steps", {}).get("video") or {}).get("result") or {}
    raw = result.get("final_output_path")
    if not raw:
        raise HTTPException(404, "This run has no video output")
    path = Path(raw).resolve()
    if not path.is_relative_to(svc.files_dir.resolve()):
        raise HTTPException(404, "This run has no video output")
    if not path.exists():
        raise HTTPException(410, "The output file is no longer on disk")
    return FileResponse(path, media_type="video/mp4", filename=path.name)


# -------------------------------------------------------------- approvals
@router.get("/approvals")
def list_approvals(status: str | None = None, svc: HubServices = Depends(get_services)) -> dict:
    if status not in (None, "pending", "approved", "rejected", "revise"):
        raise HTTPException(400, "status must be pending, approved, rejected or revise")
    return {"items": [i.to_dict() for i in svc.approvals.list(status=status)]}


@router.post("/approvals/{item_id}/decision")
def decide(item_id: str, body: DecisionRequest, background: BackgroundTasks, svc: HubServices = Depends(get_services)) -> dict:
    try:
        item = svc.supervisor.decide(item_id, body.decision, body.comment, body.reviewer)
    except ApprovalNotFound as exc:
        raise HTTPException(404, "No such approval item") from exc
    except AlreadyDecided as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    background.add_task(svc.supervisor.follow_up, item.id)
    return item.to_dict()


# ------------------------------------------------------------- connectors
@router.get("/connectors")
def list_connectors(svc: HubServices = Depends(get_services)) -> dict:
    return {"connectors": svc.connectors.list()}


@router.post("/connectors", status_code=201)
def add_connector(body: ConnectorCreate, svc: HubServices = Depends(get_services)) -> dict:
    try:
        return svc.connectors.add(body.name, body.url, body.kind, body.events, body.secret).public()
    except ConnectorError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/connectors/{name}", status_code=204)
def remove_connector(name: str, svc: HubServices = Depends(get_services)) -> None:
    if not svc.connectors.remove(name):
        raise HTTPException(404, "No such connector")


@router.post("/connectors/{name}/test")
def test_connector(name: str, svc: HubServices = Depends(get_services)) -> dict:
    try:
        return svc.connectors.test(name)
    except ConnectorError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/deliveries")
def deliveries(limit: int = 50, svc: HubServices = Depends(get_services)) -> dict:
    return {"deliveries": svc.connectors.deliveries(max(1, min(limit, 200)))}


# -------------------------------------------------------------------- roi
@router.get("/roi")
def roi(include_synthetic: bool = False, svc: HubServices = Depends(get_services)) -> dict:
    return svc.metrics.summary(svc.prices(), include_synthetic)


@router.get("/roi/baselines")
def get_baselines(svc: HubServices = Depends(get_services)) -> dict:
    return {"baselines": svc.metrics.baselines(), "basis": "operator_assumption"}


@router.put("/roi/baselines")
def put_baselines(body: BaselinesRequest, svc: HubServices = Depends(get_services)) -> dict:
    try:
        saved = svc.metrics.set_baselines({k: v.model_dump() for k, v in body.baselines.items()})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"baselines": saved, "basis": "operator_assumption"}


@router.get("/feedback")
def feedback(svc: HubServices = Depends(get_services)) -> dict:
    return {"stats": svc.feedback.stats(), "lessons": svc.feedback.lessons(limit=10)}


# ---------------------------------------------------------------- inbound
@router.get("/inbound-sources")
def list_inbound_sources(svc: HubServices = Depends(get_services)) -> dict:
    return {"sources": svc.inbound.list(), "signing": "X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw request body, key = the source secret>"}


@router.post("/inbound-sources", status_code=201)
def create_inbound_source(body: InboundSourceCreate, svc: HubServices = Depends(get_services)) -> dict:
    try:
        src, secret = svc.inbound.add(body.name, body.defaults, body.secret, body.max_per_hour)
    except InboundError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {
        **src.public(), "secret": secret, "secret_note": "Shown once. Store it in the sending app now.",
        "endpoint": f"/hub/inbound/{src.name}",
    }


@router.delete("/inbound-sources/{name}")
def delete_inbound_source(name: str, svc: HubServices = Depends(get_services)) -> dict:
    if not svc.inbound.remove(name):
        raise HTTPException(404, "No such source")
    return {"deleted": name}


@router.get("/inbound-events")
def inbound_events(limit: int = 50, svc: HubServices = Depends(get_services)) -> dict:
    return {"events": svc.inbound.events(min(max(limit, 1), 200))}


async def _read_limited(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(413, f"Body is larger than {MAX_BODY_BYTES} bytes.")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(413, f"Body is larger than {MAX_BODY_BYTES} bytes.")
        chunks.append(chunk)
    return b"".join(chunks)


@inbound_router.post("/{source}")
async def receive_inbound(
    source: str,
    request: Request,
    background: BackgroundTasks,
    svc: HubServices = Depends(get_services),
    x_hub_signature_256: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None),
):
    """An outside app posts JSON brief fields; the hub verifies, deduplicates, and starts a brief run."""
    reg = svc.inbound
    body = await _read_limited(request)
    try:
        src = reg.authenticate(source, body, x_hub_signature_256)
    except InboundError as exc:
        reg.record(source if reg.has(source) else "(unknown)", "rejected", "bad signature or unknown source", persist=False)
        raise HTTPException(exc.status, str(exc)) from exc
    try:
        brief_request = reg.build_request(src, body)
        key = reg.dedupe_key(idempotency_key, body)
        existing = reg.find_duplicate(src.name, key)
        if existing:
            reg.record(src.name, "duplicate", "same request already accepted", existing)
            return JSONResponse({"run_id": existing, "duplicate": True}, status_code=200)
        reg.check_rate(src)
        if not svc.llm_configured():
            raise InboundError("ANTHROPIC_API_KEY is not set on the server, so briefs cannot be drafted.", 503)
        run = _create(svc, {"brief": brief_request, "origin": f"inbound:{src.name}"})
    except InboundError as exc:
        reg.record(src.name, "rejected", str(exc))
        raise HTTPException(exc.status, str(exc)) from exc
    reg.accept(src.name, key, run["run_id"])
    reg.record(src.name, "accepted", "", run["run_id"])
    background.add_task(svc.supervisor.execute, run["run_id"])
    return JSONResponse({"run_id": run["run_id"], "status": run["status"], "duplicate": False}, status_code=202)
