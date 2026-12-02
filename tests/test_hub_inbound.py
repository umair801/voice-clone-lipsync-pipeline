"""Inbound webhook: signing, deduplication, limits, and the notification that a person is needed."""
import json

import pytest
from fastapi.testclient import TestClient

import api.hub as hub_api
from core.config import settings
from hub.inbound import MAX_BODY_BYTES, InboundError, InboundRegistry, sign_body
from tests.hub_helpers import make_hub

KEY = {"X-API-Key": "test-key"}
PAYLOAD = {"goal": "Launch the spring campaign", "product": "Widget", "target_seconds": 30, "ignored_field": "x"}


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


def make_source(client, name="zapier", **extra):
    r = client.post("/hub/inbound-sources", headers=KEY, json={"name": name, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def send(client, secret, payload=PAYLOAD, name="zapier", headers=None, raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    h = {"X-Hub-Signature-256": sign_body(secret, body), "Content-Type": "application/json", **(headers or {})}
    return client.post(f"/hub/inbound/{name}", content=body, headers=h)


def test_secret_is_shown_once_and_never_listed(ctx):
    client, _, _ = ctx
    created = make_source(client)
    assert len(created["secret"]) >= 32 and created["endpoint"] == "/hub/inbound/zapier"
    listed = client.get("/hub/inbound-sources", headers=KEY).text
    assert created["secret"] not in listed and '"has_secret":true' in listed.replace(" ", "")


def test_management_routes_need_the_hub_key(ctx):
    client, _, _ = ctx
    assert client.get("/hub/inbound-sources").status_code == 401
    assert client.post("/hub/inbound-sources", json={"name": "abc"}).status_code == 401
    assert client.get("/hub/inbound-events").status_code == 401


def test_signed_request_starts_a_brief_run_and_stops_at_approval(ctx):
    client, hub, hooks = ctx
    secret = make_source(client)["secret"]
    r = send(client, secret)
    assert r.status_code == 202 and r.json()["duplicate"] is False
    run = hub.runs.get(r.json()["run_id"])
    assert run["status"] == "awaiting_approval" and run["request"]["origin"] == "inbound:zapier"
    assert "ignored_field" not in run["request"]["brief"]  # only brief fields are read
    assert hooks.brief_calls == 1
    summary = [x for x in client.get("/hub/runs", headers=KEY).json()["runs"] if x["run_id"] == run["run_id"]][0]
    assert summary["origin"] == "inbound:zapier"


@pytest.mark.parametrize("make_headers", [
    lambda s, b: {},  # no signature
    lambda s, b: {"X-Hub-Signature-256": "sha256=" + "0" * 64},
    lambda s, b: {"X-Hub-Signature-256": sign_body("wrong-secret-wrong-secret", b)},
    lambda s, b: {"X-Hub-Signature-256": sign_body(s, b).removeprefix("sha256=")},  # no scheme prefix
])
def test_bad_signatures_are_refused_with_one_answer(ctx, make_headers):
    client, hub, hooks = ctx
    secret = make_source(client)["secret"]
    body = json.dumps(PAYLOAD).encode()
    r = client.post("/hub/inbound/zapier", content=body, headers=make_headers(secret, body))
    unknown = client.post("/hub/inbound/nosuch", content=body, headers={"X-Hub-Signature-256": sign_body(secret, body)})
    assert r.status_code == 401 and unknown.status_code == 401 and r.json() == unknown.json()
    assert hooks.brief_calls == 0 and hub.runs.list() == []


def test_tampered_body_is_refused(ctx):
    client, _, hooks = ctx
    secret = make_source(client)["secret"]
    body = json.dumps(PAYLOAD).encode()
    r = client.post("/hub/inbound/zapier", content=body + b" ", headers={"X-Hub-Signature-256": sign_body(secret, body)})
    assert r.status_code == 401 and hooks.brief_calls == 0


def test_same_request_twice_makes_one_run(ctx):
    client, hub, hooks = ctx
    secret = make_source(client)["secret"]
    first = send(client, secret)
    again = send(client, secret)
    assert again.status_code == 200 and again.json() == {"run_id": first.json()["run_id"], "duplicate": True}
    assert len(hub.runs.list()) == 1 and hooks.brief_calls == 1


def test_idempotency_key_separates_identical_bodies(ctx):
    client, hub, _ = ctx
    secret = make_source(client)["secret"]
    a = send(client, secret, headers={"Idempotency-Key": "order-1"})
    b = send(client, secret, headers={"Idempotency-Key": "order-2"})
    c = send(client, secret, headers={"Idempotency-Key": "order-1"})
    assert a.json()["run_id"] != b.json()["run_id"] and c.json()["duplicate"] is True
    assert len(hub.runs.list()) == 2


def test_hourly_cap_protects_spend(ctx):
    client, hub, _ = ctx
    secret = make_source(client, max_per_hour=2)["secret"]
    codes = [send(client, secret, {**PAYLOAD, "goal": f"Launch number {i}"}).status_code for i in range(4)]
    assert codes == [202, 202, 429, 429] and len(hub.runs.list()) == 2


def test_invalid_payloads_are_400_and_start_nothing(ctx):
    client, hub, _ = ctx
    secret = make_source(client)["secret"]
    assert send(client, secret, {"product": "no goal"}).status_code == 400
    assert send(client, secret, {"goal": "ok goal", "target_seconds": 5}).status_code == 400
    assert send(client, secret, raw=b"not json").status_code == 400
    assert send(client, secret, raw=b"[1,2]").status_code == 400
    assert hub.runs.list() == []


def test_defaults_fill_gaps_and_payload_wins(ctx):
    client, hub, _ = ctx
    secret = make_source(client, defaults={"audience": "ops managers", "tone": "direct", "target_seconds": 45})["secret"]
    run_id = send(client, secret, {"goal": "Explain the new dashboard", "tone": "playful"}).json()["run_id"]
    brief = hub.runs.get(run_id)["request"]["brief"]
    assert brief["audience"] == "ops managers" and brief["tone"] == "playful" and brief["target_seconds"] == 45


def test_oversized_body_is_refused_before_any_work(ctx):
    client, hub, hooks = ctx
    secret = make_source(client)["secret"]
    big = json.dumps({"goal": "x" * (MAX_BODY_BYTES + 10)}).encode()
    assert send(client, secret, raw=big).status_code == 413
    assert hooks.brief_calls == 0


def test_source_settings_are_validated(ctx):
    client, _, _ = ctx
    for bad in [{"name": "A"}, {"name": "Bad Name"}, {"name": "ok-name", "defaults": {"nope": 1}}, {"name": "ok-name", "secret": "short"}]:
        assert client.post("/hub/inbound-sources", headers=KEY, json=bad).status_code == 400, bad
    make_source(client, "dup-name")
    assert client.post("/hub/inbound-sources", headers=KEY, json={"name": "dup-name"}).status_code == 409


def test_deleted_source_stops_working(ctx):
    client, _, _ = ctx
    secret = make_source(client)["secret"]
    assert client.delete("/hub/inbound-sources/zapier", headers=KEY).status_code == 200
    assert send(client, secret).status_code == 401
    assert client.delete("/hub/inbound-sources/zapier", headers=KEY).status_code == 404


def test_event_log_has_outcomes_and_no_payload_content(ctx):
    client, _, _ = ctx
    secret = make_source(client)["secret"]
    send(client, secret, {**PAYLOAD, "goal": "Secret product codename Falcon"})
    send(client, "wrong-secret-wrong-secret")
    send(client, secret, {"product": "no goal"})
    ev = client.get("/hub/inbound-events", headers=KEY).json()["events"]
    assert [e["outcome"] for e in ev] == ["rejected", "rejected", "accepted"]
    assert "Falcon" not in json.dumps(ev) and "wrong-secret" not in json.dumps(ev)


def test_unauthenticated_noise_is_not_written_to_disk(tmp_path):
    reg = InboundRegistry(tmp_path / "inbound.json")
    reg.record("(unknown)", "rejected", "x", persist=False)
    assert not (tmp_path / "inbound.json").exists() and len(reg.events()) == 1


def test_state_survives_a_restart(tmp_path):
    reg = InboundRegistry(tmp_path / "inbound.json")
    src, secret = reg.add("crm", {"tone": "direct"})
    reg.accept("crm", "b:abc", "11111111-2222-4333-8444-555555555555")
    again = InboundRegistry(tmp_path / "inbound.json")
    assert again.authenticate("crm", b"{}", sign_body(secret, b"{}")).name == "crm"
    assert again.find_duplicate("crm", "b:abc") == "11111111-2222-4333-8444-555555555555"
    with pytest.raises(InboundError):
        again.authenticate("crm", b"{}", "sha256=bad")


def test_briefs_unavailable_without_a_model_key_is_503(ctx):
    client, hub, _ = ctx
    secret = make_source(client)["secret"]
    hub.llm_configured = lambda: False
    assert send(client, secret).status_code == 503 and hub.runs.list() == []


# ------------------------------------------------- notifying the team
def test_connector_is_told_when_approval_is_needed_once_only(ctx):
    client, hub, hooks = ctx
    client.post("/hub/connectors", headers=KEY, json={"name": "team-chat", "url": "https://hooks.example.com/x", "kind": "slack", "events": ["approval.requested", "run.completed"]})
    secret = make_source(client)["secret"]
    run_id = send(client, secret).json()["run_id"]
    assert hooks.events() == ["approval.requested"]
    slack_text = hooks.posts[0][1]["text"]
    assert slack_text.startswith("[approval.requested] Approval needed:") and run_id[:8] in slack_text
    hub.supervisor.execute(run_id)  # a second pass must not notify again while still pending
    assert hooks.events() == ["approval.requested"]
    item = hub.approvals.find(run_id, "brief_review")
    client.post(f"/hub/approvals/{item.id}/decision", headers=KEY, json={"decision": "approved", "reviewer": "ana"})
    assert hooks.events() == ["approval.requested", "run.completed"]
