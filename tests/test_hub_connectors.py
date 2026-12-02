"""Webhook connectors: URL safety, signing, retries, redaction, delivery log."""
import hashlib
import hmac
import json

import pytest
import requests
from tenacity import wait_none

import hub.connectors as conn
from core.config import settings
from hub.connectors import ConnectorError, ConnectorRegistry, sign


@pytest.fixture(autouse=True)
def _public(monkeypatch):
    """No real DNS in tests: treat every https host as public unless a test says otherwise."""
    monkeypatch.setattr(conn, "is_public_url", lambda url: True)
    monkeypatch.setattr(settings, "hub_allow_private_webhooks", False)


class Recorder:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        s = self.statuses.pop(0) if self.statuses else 200
        if isinstance(s, Exception):
            raise s
        return s


def reg(statuses=(), **kw):
    rec = Recorder(statuses)
    return ConnectorRegistry(post=rec, wait=wait_none(), **kw), rec


# ---------------------------------------------------------------- add rules
def test_add_requires_https(monkeypatch):
    r, _ = reg()
    with pytest.raises(ConnectorError, match="https"):
        r.add("crm", "http://example.com/hook")
    assert r.add("crm", "https://example.com/hook").name == "crm"


def test_add_refuses_non_public_hosts(monkeypatch):
    monkeypatch.setattr(conn, "is_public_url", lambda url: False)
    r, _ = reg()
    with pytest.raises(ConnectorError, match="public"):
        r.add("crm", "https://internal.local/hook")


def test_private_hosts_only_with_explicit_dev_flag(monkeypatch):
    monkeypatch.setattr(conn, "is_public_url", lambda url: False)
    monkeypatch.setattr(settings, "hub_allow_private_webhooks", True)
    r, _ = reg()
    assert r.add("dev", "http://localhost:5678/hook").name == "dev"
    with pytest.raises(ConnectorError):
        r.add("bad", "ftp://localhost/x")


@pytest.mark.parametrize("name", ["", "Bad Name", "-x", "a" * 41, "UPPER"])
def test_bad_names_rejected(name):
    r, _ = reg()
    with pytest.raises(ConnectorError):
        r.add(name, "https://example.com/h")


def test_bad_kind_and_events_rejected():
    r, _ = reg()
    with pytest.raises(ConnectorError):
        r.add("x", "https://example.com/h", kind="smtp")
    with pytest.raises(ConnectorError):
        r.add("x", "https://example.com/h", events=[""])


# ---------------------------------------------------------------- redaction
def test_secret_never_listed_or_logged(tmp_path):
    p = tmp_path / "c.json"
    r, rec = reg(path=p)
    r.add("crm", "https://example.com/h", secret="s3cret")
    listed = r.list()
    assert listed[0]["has_secret"] is True and "s3cret" not in json.dumps(listed)
    assert "secret" not in listed[0]
    r.dispatch("brief.approved", {"title": "t"}, run_id="run-1")
    assert "s3cret" not in json.dumps(r.deliveries())
    # the secret is persisted (the registry must sign after restart) but never returned
    again = ConnectorRegistry(path=p, post=rec, wait=wait_none())
    assert again.get("crm").secret == "s3cret"
    assert "secret" not in again.list()[0] and "s3cret" not in json.dumps(again.list())


# ------------------------------------------------------------------ signing
def test_signature_matches_independent_hmac():
    r, rec = reg()
    r.add("crm", "https://example.com/h", secret="k")
    r.dispatch("video.approved", {"a": 1}, run_id="r")
    call = rec.calls[0]
    expected = "sha256=" + hmac.new(b"k", call["body"], hashlib.sha256).hexdigest()
    assert call["headers"]["X-Hub-Signature-256"] == expected == sign("k", call["body"])
    assert call["headers"]["X-Hub-Event"] == "video.approved"


def test_no_secret_means_no_signature_header():
    r, rec = reg()
    r.add("crm", "https://example.com/h")
    r.dispatch("video.approved", {})
    assert "X-Hub-Signature-256" not in rec.calls[0]["headers"]


# ---------------------------------------------------------------- payloads
def test_json_payload_shape():
    r, rec = reg()
    r.add("crm", "https://example.com/h")
    r.dispatch("brief.approved", {"title": "Spring launch"}, run_id="abc")
    body = json.loads(rec.calls[0]["body"])
    assert body["event"] == "brief.approved" and body["run_id"] == "abc"
    assert body["data"] == {"title": "Spring launch"} and "sent_at" in body


def test_slack_payload_is_text_only():
    r, rec = reg()
    r.add("chat", "https://hooks.example.com/x", kind="slack")
    r.dispatch("brief.approved", {"title": "Spring launch"}, run_id="1234567890")
    assert json.loads(rec.calls[0]["body"]) == {"text": "[brief.approved] Spring launch (run 12345678)"}


# ------------------------------------------------------------- subscriptions
def test_only_subscribed_connectors_receive_event():
    r, rec = reg()
    r.add("a", "https://a.example.com/h", events=["brief.approved"])
    r.add("b", "https://b.example.com/h", events=["video.approved"])
    r.add("c", "https://c.example.com/h")  # defaults to everything
    out = r.dispatch("brief.approved", {})
    assert sorted(x["connector"] for x in out) == ["a", "c"]
    assert sorted(c["url"] for c in rec.calls) == ["https://a.example.com/h", "https://c.example.com/h"]


def test_prefix_wildcards_are_refused_not_silently_dead():
    r, _ = reg()
    with pytest.raises(ConnectorError, match="wildcard"):
        r.add("v", "https://v.example.com/h", events=["video.*"])
    r.add("v", "https://v.example.com/h", events=["video.approved", "video.rejected"])
    assert r.dispatch("video.rejected", {}) and not r.dispatch("brief.rejected", {})


# ------------------------------------------------------------------ retries
def test_retries_5xx_then_succeeds():
    r, rec = reg([503, 502, 200])
    r.add("crm", "https://example.com/h")
    rec_out = r.dispatch("run.completed", {})[0]
    assert rec_out["status"] == "sent" and rec_out["attempts"] == 3 and rec_out["http_status"] == 200


def test_retries_429_and_network_errors():
    r, rec = reg([429, requests.exceptions.ConnectionError("x"), 204])
    r.add("crm", "https://example.com/h")
    out = r.dispatch("run.completed", {})[0]
    assert out["status"] == "sent" and out["attempts"] == 3


def test_4xx_is_not_retried():
    r, rec = reg([404, 200])
    r.add("crm", "https://example.com/h")
    out = r.dispatch("run.completed", {})[0]
    assert out["status"] == "failed" and out["attempts"] == 1 and "not retried" in out["error"]
    assert len(rec.calls) == 1


def test_gives_up_after_attempt_limit_and_records_it():
    r, rec = reg([500, 500, 500, 200])
    r.add("crm", "https://example.com/h")
    out = r.dispatch("run.failed", {})[0]
    assert out["status"] == "failed" and out["attempts"] == 3 and "gave up" in out["error"]
    assert out["http_status"] == 500 and len(rec.calls) == 3


def test_dispatch_never_raises_and_one_bad_connector_does_not_block_others(monkeypatch):
    r, rec = reg()
    r.add("bad", "https://bad.example.com/h")
    r.add("good", "https://good.example.com/h")
    real = r._send

    def flaky(c, *a, **k):
        if c.name == "bad":
            raise RuntimeError("boom")
        return real(c, *a, **k)

    monkeypatch.setattr(r, "_send", flaky)
    out = {x["connector"]: x for x in r.dispatch("brief.approved", {})}
    assert out["bad"]["status"] == "failed" and out["good"]["status"] == "sent"


# ------------------------------------------------------- log, test, persist
def test_delivery_log_newest_first_and_capped(tmp_path):
    r, _ = reg()
    r.add("crm", "https://example.com/h")
    for i in range(3):
        r.dispatch(f"run.completed", {}, run_id=f"r{i}")
    log = r.deliveries()
    assert [d["run_id"] for d in log] == ["r2", "r1", "r0"]
    assert len(r.deliveries(limit=2)) == 2


def test_test_endpoint_sends_connector_test_event():
    r, rec = reg()
    r.add("crm", "https://example.com/h")
    out = r.test("crm")
    assert out["status"] == "sent" and out["event"] == "connector.test"
    assert r.deliveries()[0]["event"] == "connector.test"
    with pytest.raises(ConnectorError):
        r.test("missing")


def test_remove_and_persistence(tmp_path):
    p = tmp_path / "c.json"
    r, rec = reg(path=p)
    r.add("crm", "https://example.com/h")
    r.dispatch("run.completed", {})
    again = ConnectorRegistry(path=p, post=rec, wait=wait_none())
    assert [c["name"] for c in again.list()] == ["crm"] and len(again.deliveries()) == 1
    assert again.remove("crm") is True and again.remove("crm") is False
    assert ConnectorRegistry(path=p).list() == []


# ------------------------------------------------- send-time address re-check
def test_address_is_rechecked_at_send_time(monkeypatch):
    r, rec = reg()
    r.add("crm", "https://example.com/h")
    monkeypatch.setattr(conn, "is_public_url", lambda url: False)  # DNS now points somewhere private
    out = r.dispatch("run.completed", {})[0]
    assert out["status"] == "failed" and "public address" in out["error"] and out["attempts"] == 0
    assert rec.calls == []  # nothing was sent


def test_hub_files_are_owner_only(tmp_path):
    import os, stat
    from hub.storage import write_json_atomic
    p = tmp_path / "connectors.json"
    write_json_atomic(p, {"x": 1})
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
