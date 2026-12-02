"""
Human approval queue.

Nothing the system produces is final until a person decides on it. Each
workflow output (a brief, a finished video, a forecast report) becomes one
item here. A decision is recorded once and cannot be changed afterwards, so
the audit trail stays honest. What happens next (feedback memory, connector
events, resuming the run) is the supervisor's job, not the queue's.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .storage import read_json, write_json_atomic

DECISIONS = ("approved", "rejected", "revise")
KINDS = ("brief", "video", "forecast")


class ApprovalError(Exception):
    pass


class ApprovalNotFound(ApprovalError):
    pass


class AlreadyDecided(ApprovalError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ApprovalItem:
    id: str
    run_id: str
    step: str
    kind: str
    title: str
    summary: dict = field(default_factory=dict)
    status: str = "pending"  # pending | approved | rejected | revise
    created_at: str = field(default_factory=_now)
    decided_at: str | None = None
    reviewer: str = ""
    comment: str = ""
    synthetic: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


class ApprovalQueue:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._items: dict[str, ApprovalItem] = {}
        for raw in read_json(self._path, []):
            try:
                item = ApprovalItem(**raw)
            except TypeError:
                continue
            self._items[item.id] = item

    def _save(self) -> None:
        if self._path:
            write_json_atomic(self._path, [i.to_dict() for i in self._items.values()])

    def create(self, run_id: str, step: str, kind: str, title: str, summary: dict | None = None, synthetic: bool = False) -> ApprovalItem:
        """Idempotent per (run_id, step): a second call returns the existing item."""
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        with self._lock:
            for item in self._items.values():
                if item.run_id == run_id and item.step == step:
                    return item
            item = ApprovalItem(
                id=str(uuid.uuid4()), run_id=run_id, step=step, kind=kind,
                title=title, summary=summary or {}, synthetic=synthetic,
            )
            self._items[item.id] = item
            self._save()
            return item

    def get(self, item_id: str) -> ApprovalItem | None:
        with self._lock:
            return self._items.get(item_id)

    def find(self, run_id: str, step: str) -> ApprovalItem | None:
        with self._lock:
            return next((i for i in self._items.values() if i.run_id == run_id and i.step == step), None)

    def list(self, status: str | None = None, run_id: str | None = None) -> list[ApprovalItem]:
        with self._lock:
            items = list(self._items.values())
        if status:
            items = [i for i in items if i.status == status]
        if run_id:
            items = [i for i in items if i.run_id == run_id]
        return sorted(items, key=lambda i: i.created_at, reverse=True)

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for i in self._items.values() if i.status == "pending")

    def decide(self, item_id: str, decision: str, comment: str = "", reviewer: str = "") -> ApprovalItem:
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {DECISIONS}")
        if decision in ("rejected", "revise") and not comment.strip():
            raise ValueError("a comment is required when rejecting or asking for changes")
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                raise ApprovalNotFound(item_id)
            if item.status != "pending":
                raise AlreadyDecided(f"item was already {item.status}")
            item.status = decision
            item.comment = comment.strip()
            item.reviewer = reviewer.strip()
            item.decided_at = _now()
            self._save()
            return item
