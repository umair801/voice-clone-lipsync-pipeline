"""Hub HTTP API: access control, validation, sanitised output, the full approval loop."""
import io
import json

import pytest
from fastapi.testclient import TestClient

import api.hub as hub_api
from core.config import settings
from tests.hub_helpers import BRIEF_REQ, RUN_ID, make_hub

KEY = {"X-API-Key": "test-key"}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pipeline_api_key", "test-key")
    monkeypatch.setattr(settings, "hub_allow_open_access", False)
    monkeypatch.setattr("hub.connectors.is_public_url", lambda u: True)
    hub, hooks = make_hub(tmp_path, monkeypatch)
    from main import app
    app.dependency_overrides[hub_api.get_services] = lambda: hub
    client = TestClient(app)
    yield client, hub, hooks
    app.dependency_overrides.clear()


def video_form(**extra):
    files = {"source_audio": ("read.wav", io.BytesIO(b"RIFFfake"), "audio/wav"),
             "reference_video": ("ref.mp4", io.BytesIO(b"fakevideo"), "video/mp4")}
    return {"files": files, "data": extra}


def post_video(client, **extra):
    return client.post("/hub/runs/video", headers=KEY, **video_form(**extra))


# ---------------------------------------------------------------- access
def test_hub_is_closed_without_a_server_key(ctx, monkeypatch):
    client, _, _ = ctx
    monkeypatch.setattr(settings, "pipeline_api_key", None)
    r = client.get("/hub/status")
    assert r.status_code == 503 and "PIPELINE_API_KEY" in r.json()["detail"]
    monkeypatch.setattr(settings, "hub_allow_open_access", True)
    assert client.get("/hub/status").status_code == 200


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}, {"X-API-Key": ""}])
def test_every_route_rejects_a_missing_or_wrong_key(ctx, headers):
    client, _, _ = ctx
    for method, path in [("get", "/hub/status"), ("get", "/hub/runs"), ("get", "/hub/approvals"), ("get", "/hub/roi"),
                         ("get", "/hub/connectors"), ("post", "/hub/runs/brief"), ("get", f"/hub/runs/{RUN_ID}/output")]:
        assert getattr(client, method)(path, headers=headers).status_code == 401, path


def test_status_has_no_secrets_and_reports_setup(ctx):
    client, _, _ = ctx
    body = client.get("/hub/status", headers=KEY).json()
    assert set(body["configured"]) == {"brief_model", "transcription", "lipsync", "voice_conversion"}
    assert all(isinstance(v, bool) for v in body["configured"].values())
    assert "test-key" not in json.dumps(body)


# ------------------------------------------------------------------ brief
def test_brief_run_loop_over_http(ctx):
    client, hub, hooks = ctx
    r = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ)
    assert r.status_code == 202
    rid = r.json()["run_id"]
    run = client.get(f"/hub/runs/{rid}", headers=KEY).json()  # background task already ran
    assert run["status"] == "awaiting_approval" and len(run["approvals"]) == 1
    item = run["approvals"][0]
    assert client.get("/hub/approvals?status=pending", headers=KEY).json()["items"][0]["id"] == item["id"]
    bad = client.post(f"/hub/approvals/{item['id']}/decision", headers=KEY, json={"decision": "rejected", "comment": ""})
    assert bad.status_code == 400
    ok = client.post(f"/hub/approvals/{item['id']}/decision", headers=KEY, json={"decision": "approved", "reviewer": "Umair"})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    assert client.get(f"/hub/runs/{rid}", headers=KEY).json()["status"] == "completed"
    again = client.post(f"/hub/approvals/{item['id']}/decision", headers=KEY, json={"decision": "approved"})
    assert again.status_code == 409
    assert client.post("/hub/approvals/nope/decision", headers=KEY, json={"decision": "approved"}).status_code == 404


def test_brief_run_needs_a_configured_model(ctx):
    client, hub, _ = ctx
    hub.llm_configured = lambda: False
    r = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ)
    assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]
    assert hub.runs.list() == []


def test_invalid_brief_body_is_422(ctx):
    client, _, _ = ctx
    assert client.post("/hub/runs/brief", headers=KEY, json={"goal": "x"}).status_code == 422


# ------------------------------------------------------------------ video
def test_video_run_hides_server_paths_and_serves_output_only_after_it_exists(ctx):
    client, hub, hooks = ctx
    r = post_video(client)
    assert r.status_code == 202
    rid = r.json()["run_id"]
    assert len(hooks.video_calls) == 1
    run = client.get(f"/hub/runs/{rid}", headers=KEY).json()
    blob = json.dumps(run)
    assert str(hub.files_dir) not in blob and "audio_path" not in blob and "final_output_path" not in blob
    assert run["steps"]["video"]["result"]["has_output"] is True
    # the fake runner never wrote a file, so the output route must say so honestly
    assert client.get(f"/hub/runs/{rid}/output", headers=KEY).status_code == 410
    out = hub.files_dir / rid / "out" / "final.mp4"
    out.parent.mkdir(parents=True, exist_ok=True); out.write_bytes(b"video-bytes")
    got = client.get(f"/hub/runs/{rid}/output", headers=KEY)
    assert got.status_code == 200 and got.content == b"video-bytes"


def test_video_upload_validation(ctx):
    client, hub, hooks = ctx
    bad_ext = client.post("/hub/runs/video", headers=KEY, files={
        "source_audio": ("read.exe", io.BytesIO(b"x"), "application/octet-stream"),
        "reference_video": ("ref.mp4", io.BytesIO(b"x"), "video/mp4")})
    assert bad_ext.status_code == 400
    assert post_video(client, max_segment_seconds="1").status_code == 400
    assert post_video(client, max_segment_seconds="9999").status_code == 400
    both = post_video(client, brief_run_id=RUN_ID, brief_request=json.dumps(BRIEF_REQ))
    assert both.status_code == 400
    unapproved = post_video(client, brief_run_id=RUN_ID)
    assert unapproved.status_code == 400
    assert post_video(client, brief_request="{not json").status_code == 400
    assert hooks.video_calls == [] and hub.runs.list() == []
    assert not (hub.files_dir.exists() and any(hub.files_dir.iterdir()))  # rejected uploads leave no files behind


def test_video_with_brief_request_waits_for_brief_approval(ctx):
    client, hub, hooks = ctx
    rid = post_video(client, brief_request=json.dumps(BRIEF_REQ)).json()["run_id"]
    assert hooks.video_calls == []
    assert client.get(f"/hub/runs/{rid}", headers=KEY).json()["status"] == "awaiting_approval"
    item = hub.approvals.find(rid, "brief_review")
    client.post(f"/hub/approvals/{item.id}/decision", headers=KEY, json={"decision": "approved"})
    assert len(hooks.video_calls) == 1


def test_output_route_cannot_leave_the_files_directory(ctx):
    client, hub, _ = ctx
    rid = post_video(client).json()["run_id"]
    run = hub.runs.get(rid)
    secret = hub.data_dir / "feedback.json"
    secret.write_text("private")
    run["steps"]["video"]["result"]["final_output_path"] = str(secret)
    hub.runs.save(run)
    assert client.get(f"/hub/runs/{rid}/output", headers=KEY).status_code == 404
    assert client.get("/hub/runs/..%2f..%2fetc/output", headers=KEY).status_code == 404
    assert client.get("/hub/runs/not-a-uuid", headers=KEY).status_code == 404


# --------------------------------------------------------------- forecast
def test_forecast_sample_run_and_roi_exclusion(ctx):
    client, hub, _ = ctx
    r = client.post("/hub/runs/forecast", headers=KEY, data={"use_sample": "true"})
    assert r.status_code == 202
    rid = r.json()["run_id"]
    run = client.get(f"/hub/runs/{rid}", headers=KEY).json()
    assert run["status"] == "awaiting_approval" and run["synthetic"] is True
    default = client.get("/hub/roi", headers=KEY).json()
    assert default["workflows"]["forecast"]["runs"] == 0 and default["excluded_synthetic_runs"] == 1
    inc = client.get("/hub/roi?include_synthetic=true", headers=KEY).json()
    assert inc["workflows"]["forecast"]["runs"] == 1
    assert any("Do not quote" in n for n in inc["notes"])


def test_forecast_requires_input_and_csv_files(ctx):
    client, _, _ = ctx
    assert client.post("/hub/runs/forecast", headers=KEY, data={}).status_code == 400
    r = client.post("/hub/runs/forecast", headers=KEY, files={"demand_csv": ("d.txt", io.BytesIO(b"x"), "text/plain")})
    assert r.status_code == 400
    r = client.post("/hub/runs/forecast", headers=KEY, data={"use_sample": "true", "inventory_json": "{bad"})
    assert r.status_code == 400


def test_forecast_csv_upload_failure_is_a_readable_failed_run(ctx):
    client, hub, _ = ctx
    r = client.post("/hub/runs/forecast", headers=KEY, files={"demand_csv": ("d.csv", io.BytesIO(b"sku,period,units\nA,nope,5\n"), "text/csv")})
    assert r.status_code == 202
    run = client.get(f"/hub/runs/{r.json()['run_id']}", headers=KEY).json()
    assert run["status"] == "failed" and run["error"]
    assert "demand_path" not in json.dumps(run)


# ----------------------------------------------------------- retry / list
def test_retry_route(ctx):
    client, hub, hooks = ctx
    hooks.brief_status = "failed"
    rid = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ).json()["run_id"]
    assert client.get(f"/hub/runs/{rid}", headers=KEY).json()["status"] == "failed"
    hooks.brief_status = "ready_for_review"
    assert client.post(f"/hub/runs/{rid}/retry", headers=KEY, json={"step": "brief"}).status_code == 202
    assert client.get(f"/hub/runs/{rid}", headers=KEY).json()["status"] == "awaiting_approval"
    assert client.post(f"/hub/runs/{rid}/retry", headers=KEY, json={"step": "brief"}).status_code == 409
    assert client.post(f"/hub/runs/{rid}/retry", headers=KEY, json={"step": "nope"}).status_code == 422


def test_list_runs_is_a_summary(ctx):
    client, _, _ = ctx
    client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ)
    rows = client.get("/hub/runs", headers=KEY).json()["runs"]
    assert len(rows) == 1 and set(rows[0]) >= {"run_id", "kind", "status", "steps"} and "request" not in rows[0]


# ------------------------------------------------------------ connectors
def test_connector_routes_and_redaction(ctx):
    client, hub, hooks = ctx
    r = client.post("/hub/connectors", headers=KEY, json={"name": "crm", "url": "https://example.com/h", "secret": "s3cret"})
    assert r.status_code == 201 and r.json()["has_secret"] is True and "s3cret" not in r.text
    assert "s3cret" not in client.get("/hub/connectors", headers=KEY).text
    assert client.post("/hub/connectors", headers=KEY, json={"name": "Bad Name", "url": "https://example.com/h"}).status_code == 400
    assert client.post("/hub/connectors", headers=KEY, json={"name": "x", "url": "http://example.com/h"}).status_code == 400
    t = client.post("/hub/connectors/crm/test", headers=KEY)
    assert t.status_code == 200 and t.json()["status"] == "sent"
    assert client.post("/hub/connectors/none/test", headers=KEY).status_code == 404
    assert client.get("/hub/deliveries", headers=KEY).json()["deliveries"][0]["event"] == "connector.test"
    assert client.delete("/hub/connectors/crm", headers=KEY).status_code == 204
    assert client.delete("/hub/connectors/crm", headers=KEY).status_code == 404


# -------------------------------------------------------------------- roi
def test_baselines_roundtrip_and_validation(ctx):
    client, _, _ = ctx
    ok = client.put("/hub/roi/baselines", headers=KEY, json={"baselines": {"brief": {"manual_minutes": 120, "review_minutes": 15}}})
    assert ok.status_code == 200 and ok.json()["basis"] == "operator_assumption"
    assert client.get("/hub/roi/baselines", headers=KEY).json()["baselines"]["brief"]["manual_minutes"] == 120
    assert client.put("/hub/roi/baselines", headers=KEY, json={"baselines": {"brief": {"manual_minutes": -5, "review_minutes": 1}}}).status_code == 422
    assert client.put("/hub/roi/baselines", headers=KEY, json={"baselines": {"dance": {"manual_minutes": 1, "review_minutes": 1}}}).status_code == 400


def test_roi_time_saved_flows_from_real_approvals(ctx):
    client, hub, _ = ctx
    client.put("/hub/roi/baselines", headers=KEY, json={"baselines": {"brief": {"manual_minutes": 90, "review_minutes": 10}}})
    rid = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ).json()["run_id"]
    item = hub.approvals.find(rid, "brief_review")
    client.post(f"/hub/approvals/{item.id}/decision", headers=KEY, json={"decision": "approved"})
    b = client.get("/hub/roi", headers=KEY).json()["workflows"]["brief"]
    assert b["runs"] == 1 and b["reviews"]["approved"] == 1
    assert b["time_saved"]["estimated_minutes"] == 80 and b["time_saved"]["basis"] == "operator_assumption"
    assert b["cost"]["amount_usd"] is None  # no prices configured: never invented


def test_feedback_route_reflects_rejections(ctx):
    client, hub, _ = ctx
    rid = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ).json()["run_id"]
    item = hub.approvals.find(rid, "brief_review")
    client.post(f"/hub/approvals/{item.id}/decision", headers=KEY, json={"decision": "rejected", "comment": "too salesy"})
    body = client.get("/hub/feedback", headers=KEY).json()
    assert body["stats"]["total"] == 1 and any("salesy" in x for x in body["lessons"])
