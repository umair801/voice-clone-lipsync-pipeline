"""
Webhook connectors: how approved work reaches the client's business tools.

A connector is a named HTTPS endpoint plus the events it subscribes to.
This is deliberately generic. Anything that accepts a webhook can receive
events: n8n, Make, Zapier, a Slack incoming webhook, a CRM automation or a
client's own service. Native API integrations (HubSpot objects, QuickBooks,
and so on) are not implemented here and would be built per client, usually
through an n8n flow listening on one of these webhooks.

Safety properties, enforced in code:
  * URLs must be https and resolve to public addresses unless
    HUB_ALLOW_PRIVATE_WEBHOOKS is set (local development only).
  * Redirects are never followed.
  * With a secret, every body is signed: X-Hub-Signature-256 = sha256=<hmac>.
  * Transient failures (network errors, HTTP 5xx and 429) are retried; other
    4xx are not. Every attempt outcome is written to the delivery log.
  * Secrets are never returned by the API or written to the log.

Events: brief.approved|rejected|revise, video.<decision>, forecast.<decision>,
run.completed, run.failed, connector.test.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests
from tenacity import RetryError, Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from core.config import settings
from core.logging import get_logger

from .research import is_public_url
from .storage import read_json, write_json_atomic

logger = get_logger(__name__)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
KINDS = ("json", "slack")
MAX_DELIVERIES = 200


class ConnectorError(ValueError):
    pass


class TransientDelivery(Exception):
    def __init__(self, status: int | None, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Connector:
    name: str
    url: str
    kind: str = "json"  # "json" generic body, "slack" {"text": ...}
    events: list[str] = field(default_factory=lambda: ["*"])
    secret: str | None = None
    enabled: bool = True

    def public(self) -> dict:
        d = asdict(self)
        d["has_secret"] = bool(d.pop("secret"))
        return d

    def subscribes_to(self, event: str) -> bool:
        return self.enabled and ("*" in self.events or event in self.events)


PostFn = Callable[[str, bytes, dict, float], int]


def _default_post(url: str, body: bytes, headers: dict, timeout: float) -> int:
    resp = requests.post(url, data=body, headers=headers, timeout=timeout, allow_redirects=False)
    return resp.status_code


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ConnectorRegistry:
    def __init__(self, path: Path | str | None = None, post: PostFn | None = None, wait=None, attempts: int = 3) -> None:
        self._path = Path(path) if path else None
        self._post = post or _default_post
        self._wait = wait or wait_exponential(multiplier=0.5, min=0.5, max=4)
        self._attempts = attempts
        self._lock = threading.Lock()
        data = read_json(self._path, {})
        self._connectors: dict[str, Connector] = {}
        self._deliveries: list[dict] = []
        if isinstance(data, dict):
            for raw in data.get("connectors", []):
                try:
                    c = Connector(**raw)
                    self._connectors[c.name] = c
                except TypeError:
                    continue
            self._deliveries = list(data.get("deliveries", []))

    def _save(self) -> None:
        if self._path:
            write_json_atomic(
                self._path,
                {"connectors": [asdict(c) for c in self._connectors.values()], "deliveries": self._deliveries[-MAX_DELIVERIES:]},
            )

    # ---- management
    def _check_url(self, url: str) -> None:
        parsed = urlparse(url)
        if settings.hub_allow_private_webhooks:
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ConnectorError("url must be http or https")
            return
        if parsed.scheme != "https":
            raise ConnectorError("url must be https")
        if not is_public_url(url):
            raise ConnectorError("url must resolve to a public address")

    def add(self, name: str, url: str, kind: str = "json", events: list[str] | None = None, secret: str | None = None) -> Connector:
        if not NAME_RE.match(name):
            raise ConnectorError("name must be 1-40 chars of lowercase letters, digits, '-' or '_'")
        if kind not in KINDS:
            raise ConnectorError(f"kind must be one of {KINDS}")
        self._check_url(url)
        events = events or ["*"]
        if not all(isinstance(e, str) and e for e in events):
            raise ConnectorError("events must be a list of event names")
        if any("*" in e and e != "*" for e in events):
            raise ConnectorError("use exact event names or a single '*'; prefix wildcards are not supported")
        c = Connector(name=name, url=url, kind=kind, events=events, secret=secret or None)
        with self._lock:
            self._connectors[name] = c
            self._save()
        return c

    def remove(self, name: str) -> bool:
        with self._lock:
            found = self._connectors.pop(name, None) is not None
            if found:
                self._save()
            return found

    def list(self) -> list[dict]:
        with self._lock:
            return [c.public() for c in self._connectors.values()]

    def get(self, name: str) -> Connector | None:
        with self._lock:
            return self._connectors.get(name)

    def deliveries(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(reversed(self._deliveries[-limit:]))

    # ---- delivery
    def _body(self, c: Connector, event: str, run_id: str | None, data: dict) -> bytes:
        if c.kind == "slack":
            title = data.get("title") or data.get("summary") or ""
            text = f"[{event}] {title}".strip()
            if run_id:
                text += f" (run {run_id[:8]})"
            return json.dumps({"text": text}).encode("utf-8")
        return json.dumps({"event": event, "run_id": run_id, "sent_at": _now(), "data": data}, default=str).encode("utf-8")

    def _send(self, c: Connector, event: str, run_id: str | None, data: dict) -> dict:
        record = {
            "id": str(uuid.uuid4()), "connector": c.name, "event": event, "run_id": run_id,
            "status": "failed", "http_status": None, "attempts": 0, "error": None, "at": _now(),
        }
        body = self._body(c, event, run_id, data)
        headers = {"Content-Type": "application/json", "X-Hub-Event": event, "User-Agent": "VoiceCloneLipsyncHub/1.0"}
        if c.secret:
            headers["X-Hub-Signature-256"] = sign(c.secret, body)

        if not settings.hub_allow_private_webhooks and not is_public_url(c.url):
            # The address was public when the connector was added. DNS can change
            # since, so it is checked again at send time. This narrows, but does not
            # fully close, DNS rebinding between this check and the connection.
            record["error"] = "refused: the URL no longer resolves to a public address"
            return record

        def attempt() -> int:
            record["attempts"] += 1
            try:
                status = self._post(c.url, body, headers, settings.hub_webhook_timeout_seconds)
            except requests.exceptions.RequestException as exc:
                raise TransientDelivery(None, f"network error: {type(exc).__name__}") from exc
            if status >= 500 or status == 429:
                raise TransientDelivery(status, f"HTTP {status}")
            return status

        try:
            retrying = Retrying(
                retry=retry_if_exception_type(TransientDelivery),
                stop=stop_after_attempt(self._attempts), wait=self._wait, reraise=False,
            )
            status = retrying(attempt)
            record["http_status"] = status
            if 200 <= status < 300:
                record["status"] = "sent"
            else:
                record["error"] = f"HTTP {status}, not retried"
        except RetryError as exc:
            last = exc.last_attempt.exception()
            record["http_status"] = getattr(last, "status", None)
            record["error"] = f"gave up after {record['attempts']} attempts: {last}"
        return record

    def dispatch(self, event: str, data: dict, run_id: str | None = None) -> list[dict]:
        """Send to every enabled connector subscribed to the event. Never raises."""
        with self._lock:
            targets = [c for c in self._connectors.values() if c.subscribes_to(event)]
        records = []
        for c in targets:
            try:
                records.append(self._send(c, event, run_id, data))
            except Exception as exc:  # noqa: BLE001 - one bad connector must not stop the others
                logger.error("connector %s failed unexpectedly: %s", c.name, exc)
                records.append({
                    "id": str(uuid.uuid4()), "connector": c.name, "event": event, "run_id": run_id,
                    "status": "failed", "http_status": None, "attempts": 0, "error": str(exc)[:200], "at": _now(),
                })
        if records:
            with self._lock:
                self._deliveries.extend(records)
                self._save()
        return records

    def test(self, name: str) -> dict:
        c = self.get(name)
        if c is None:
            raise ConnectorError(f"no connector named '{name}'")
        record = self._send(c, "connector.test", None, {"title": "Connector test from Voice-Clone Lipsync Pipeline"})
        with self._lock:
            self._deliveries.append(record)
            self._save()
        return record
