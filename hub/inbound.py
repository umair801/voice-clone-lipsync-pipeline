"""
Inbound webhooks: an outside application starts a brief run.

This is the "information arrives in one application and the system picks it up"
half of business automation. The other half (sending approved work and alerts
to other tools) is the connector registry.

Rules, stated plainly:

* Every request must carry `X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw
  body>` made with that source's secret. An unknown source, a disabled source and
  a wrong signature all get the same 401, so names cannot be probed.
* The secret is shown once, when the source is created, and never returned again.
* Only brief fields are read from the payload (the BriefRequest fields). Anything
  else is ignored. A source can carry defaults that the payload overrides.
* The same request is accepted once. The key is the `Idempotency-Key` header, or
  a hash of the body when there is none, kept for 24 hours. A sender that retries
  gets the original run id back instead of a second paid run.
* Each source has an hourly cap, because every accepted request can spend model
  and web search credits.
* The event log keeps outcomes and reasons, never payload contents.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets as secrets_lib
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from .brief_agent import BriefRequest
from .storage import read_json, write_json_atomic

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,38}$")
MAX_BODY_BYTES = 64 * 1024
DEDUPE_WINDOW = timedelta(hours=24)
MAX_KEYS = 2000
MAX_EVENTS = 200
MIN_SECRET_CHARS = 16
BRIEF_FIELDS = frozenset(BriefRequest.model_fields)


class InboundError(Exception):
    """A request or setting that is refused. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class InboundSource:
    name: str
    secret: str
    defaults: dict = field(default_factory=dict)
    max_per_hour: int = 30
    enabled: bool = True
    created_at: str = ""

    def public(self) -> dict:
        d = asdict(self)
        d["has_secret"] = bool(d.pop("secret"))
        return d


def _now() -> datetime:
    return datetime.now(timezone.utc)


def sign_body(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class InboundRegistry:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._sources: dict[str, InboundSource] = {}
        self._events: list[dict] = []
        self._keys: dict[str, dict] = {}
        data = read_json(self._path, {})
        if isinstance(data, dict):
            for raw in data.get("sources", []):
                try:
                    s = InboundSource(**raw)
                    self._sources[s.name] = s
                except TypeError:
                    continue
            self._events = list(data.get("events", []))[-MAX_EVENTS:]
            self._keys = dict(data.get("keys", {}))

    def _save(self) -> None:
        if self._path:
            write_json_atomic(self._path, {
                "sources": [asdict(s) for s in self._sources.values()],
                "events": self._events[-MAX_EVENTS:], "keys": self._keys,
            })

    # ------------------------------------------------------- management
    def add(self, name: str, defaults: dict | None = None, secret: str | None = None, max_per_hour: int = 30) -> tuple[InboundSource, str]:
        """Create a source. Returns it and the secret, which is the only time the secret is available."""
        if not NAME_RE.match(name or ""):
            raise InboundError("name must be 2 to 39 characters: lowercase letters, digits, - and _.")
        defaults = defaults or {}
        unknown = sorted(set(defaults) - BRIEF_FIELDS)
        if unknown:
            raise InboundError(f"defaults has fields a brief does not have: {', '.join(unknown)}")
        if not 1 <= max_per_hour <= 1000:
            raise InboundError("max_per_hour must be between 1 and 1000.")
        if secret is not None and len(secret) < MIN_SECRET_CHARS:
            raise InboundError(f"secret must be at least {MIN_SECRET_CHARS} characters, or leave it out to have one generated.")
        plain = secret or secrets_lib.token_urlsafe(32)
        with self._lock:
            if name in self._sources:
                raise InboundError("A source with that name already exists.", 409)
            src = InboundSource(name, plain, dict(defaults), max_per_hour, True, _now().isoformat())
            self._sources[name] = src
            self._save()
        return src, plain

    def remove(self, name: str) -> bool:
        with self._lock:
            gone = self._sources.pop(name, None) is not None
            if gone:
                self._save()
            return gone

    def list(self) -> list[dict]:
        with self._lock:
            return [s.public() for s in self._sources.values()]

    def events(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(reversed(self._events[-limit:]))

    # ---------------------------------------------------------- receiving
    def authenticate(self, name: str, body: bytes, signature: str | None) -> InboundSource:
        """The same refusal for an unknown source, a disabled one and a bad signature."""
        with self._lock:
            src = self._sources.get(name)
        expected = sign_body(src.secret if src else secrets_lib.token_hex(16), body)
        given = signature or ""
        ok = hmac.compare_digest(expected.encode("utf-8"), given.encode("utf-8"))
        if src is None or not src.enabled or not ok:
            raise InboundError("Invalid signature.", 401)
        return src

    @staticmethod
    def build_request(src: InboundSource, body: bytes) -> dict:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise InboundError("Body must be a JSON object.") from exc
        if not isinstance(payload, dict):
            raise InboundError("Body must be a JSON object.")
        merged = {**src.defaults, **{k: v for k, v in payload.items() if k in BRIEF_FIELDS}}
        try:
            return BriefRequest(**merged).model_dump()
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
            raise InboundError(f"Not a valid brief request: {problems}") from exc

    @staticmethod
    def dedupe_key(idempotency_key: str | None, body: bytes) -> str:
        if idempotency_key and idempotency_key.strip():
            return "k:" + hashlib.sha256(idempotency_key.strip()[:200].encode("utf-8")).hexdigest()
        return "b:" + hashlib.sha256(body).hexdigest()

    def find_duplicate(self, name: str, key: str) -> str | None:
        with self._lock:
            hit = self._keys.get(f"{name}:{key}")
            if hit and datetime.fromisoformat(hit["at"]) > _now() - DEDUPE_WINDOW:
                return hit["run_id"]
        return None

    def check_rate(self, src: InboundSource) -> None:
        cutoff = (_now() - timedelta(hours=1)).isoformat()
        with self._lock:
            recent = sum(1 for e in self._events if e["source"] == src.name and e["outcome"] == "accepted" and e["at"] >= cutoff)
        if recent >= src.max_per_hour:
            raise InboundError(f"This source reached its limit of {src.max_per_hour} requests per hour.", 429)

    def accept(self, name: str, key: str, run_id: str) -> None:
        with self._lock:
            self._keys[f"{name}:{key}"] = {"run_id": run_id, "at": _now().isoformat()}
            if len(self._keys) > MAX_KEYS:
                oldest = sorted(self._keys.items(), key=lambda kv: kv[1]["at"])[: len(self._keys) - MAX_KEYS]
                for k, _ in oldest:
                    del self._keys[k]
            self._save()

    def has(self, name: str) -> bool:
        with self._lock:
            return name in self._sources

    def record(self, source: str, outcome: str, reason: str = "", run_id: str | None = None, persist: bool = True) -> None:
        """`persist=False` is for unauthenticated noise: kept in memory only, so strangers cannot make the server write files."""
        with self._lock:
            self._events.append({"at": _now().isoformat(), "source": source, "outcome": outcome, "reason": reason, "run_id": run_id})
            del self._events[:-MAX_EVENTS]
            if persist:
                self._save()
