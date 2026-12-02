"""
Reviewer feedback memory: how the system improves through feedback.

Every human decision on a brief (approved, rejected, needs changes) is
stored with the reviewer's comment. The brief agent reads the most recent
rejection and revision comments and puts them in the next drafting prompt,
so a mistake a reviewer corrected once is not repeated blindly.

What this is not: it does not retrain a model. It is prompt-level memory,
bounded to the most recent lessons, stored as a small JSON file.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class FeedbackEntry:
    brief_id: str
    decision: str  # "approved" | "rejected" | "revise"
    comment: str = ""
    tags: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


VALID_DECISIONS = {"approved", "rejected", "revise"}


class FeedbackStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._entries: list[FeedbackEntry] = []
        if self._path and self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._entries = [FeedbackEntry(**item) for item in raw]
            except (ValueError, TypeError):
                # A corrupt file must not stop the app; start clean and keep the bad file aside.
                self._path.replace(self._path.with_suffix(".corrupt.json"))

    def _save(self) -> None:
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(e) for e in self._entries], indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def add(self, brief_id: str, decision: str, comment: str = "", tags: list[str] | None = None) -> FeedbackEntry:
        if decision not in VALID_DECISIONS:
            raise ValueError(f"decision must be one of {sorted(VALID_DECISIONS)}")
        entry = FeedbackEntry(brief_id=brief_id, decision=decision, comment=comment.strip(), tags=tags or [])
        with self._lock:
            self._entries.append(entry)
            self._save()
        return entry

    def lessons(self, limit: int = 5) -> list[str]:
        """Most recent distinct reviewer comments from non-approved briefs."""
        with self._lock:
            entries = list(self._entries)
        seen: set[str] = set()
        out: list[str] = []
        for e in reversed(entries):
            if e.decision == "approved" or not e.comment:
                continue
            key = e.comment.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(e.comment)
            if len(out) >= limit:
                break
        return out

    def stats(self) -> dict:
        with self._lock:
            entries = list(self._entries)
        total = len(entries)
        counts = {d: sum(1 for e in entries if e.decision == d) for d in sorted(VALID_DECISIONS)}
        return {
            "total": total,
            **counts,
            "approval_rate": round(counts["approved"] / total, 3) if total else None,
        }
