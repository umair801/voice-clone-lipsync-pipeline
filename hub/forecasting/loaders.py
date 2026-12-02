"""
CSV loaders with validation for demand, invoices and payables.

Accepted sources: a file path (str or Path), an open text file, or raw bytes
(for example an upload). Header names are case-insensitive and spaces become
underscores. Lines starting with '#' are comments. A comment line beginning
'# SYNTHETIC' marks the data as synthetic and that label travels with the
data into every report.

Validation never guesses silently. Problems are collected as Issues with row
numbers. By default any error raises DataValidationError listing all of
them; with on_error="skip" bad rows are dropped and reported instead.
Quoted fields that span several lines are not supported.

Demand file:    date, units            optional: sku (default "ALL")
Invoice file:   invoice_id, customer, issue_date, due_date, amount   optional: paid_date
Payables file:  due_date, amount       optional: description, payable_id
Dates are ISO (YYYY-MM-DD).
"""
from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from .types import DATA_SOURCE_SYNTHETIC, DATA_SOURCE_USER, DemandSeries, Invoice, Payable

MAX_REPORTED_ISSUES = 50


@dataclass(frozen=True)
class Issue:
    row: int | None
    field: str | None
    message: str
    severity: str = "error"  # "error" | "warning"

    def to_dict(self) -> dict:
        return {"row": self.row, "field": self.field, "message": self.message, "severity": self.severity}


class DataValidationError(ValueError):
    def __init__(self, issues: list[Issue]):
        self.issues = issues
        errors = [i for i in issues if i.severity == "error"]
        shown = "; ".join(
            f"row {i.row}: {i.message}" if i.row else i.message for i in errors[:5]
        )
        more = f" (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        super().__init__(f"{len(errors)} validation error(s): {shown}{more}")


@dataclass
class LoadResult:
    data: Any
    issues: list[Issue] = field(default_factory=list)
    data_source: str = DATA_SOURCE_USER
    rows_read: int = 0
    rows_used: int = 0

    def issues_dict(self) -> list[dict]:
        return [i.to_dict() for i in self.issues[:MAX_REPORTED_ISSUES]]


# --------------------------------------------------------------------------
# Low-level reading and parsing
# --------------------------------------------------------------------------
def _read_text(source) -> str:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source).decode("utf-8-sig")
    if isinstance(source, (str, Path)):
        return Path(source).read_text(encoding="utf-8-sig")
    if hasattr(source, "read"):
        text = source.read()
        return text.decode("utf-8-sig") if isinstance(text, bytes) else text
    raise TypeError("source must be a path, bytes or a file-like object")


def _read_rows(source, required: list[str], optional: list[str]) -> tuple[list[tuple[int, dict]], str, list[Issue]]:
    text = _read_text(source)
    data_source = DATA_SOURCE_USER
    lines: list[tuple[int, str]] = []
    for no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if stripped.upper().startswith("# SYNTHETIC"):
                data_source = DATA_SOURCE_SYNTHETIC
            continue
        lines.append((no, line))
    if not lines:
        raise DataValidationError([Issue(None, None, "file has no data")])

    reader = csv.reader(l for _, l in lines)
    header = [h.strip().lower().replace(" ", "_") for h in next(reader)]
    missing = [c for c in required if c not in header]
    if missing:
        raise DataValidationError([Issue(lines[0][0], None, f"missing required column(s): {', '.join(missing)}")])
    unknown = [c for c in header if c not in required and c not in optional]
    issues = [Issue(lines[0][0], c, f"unknown column '{c}' ignored", "warning") for c in unknown]

    rows: list[tuple[int, dict]] = []
    for (no, _), cells in zip(lines[1:], reader):
        if len(cells) > len(header):
            issues.append(Issue(no, None, f"row has {len(cells)} cells but header has {len(header)}"))
            continue
        cells = cells + [""] * (len(header) - len(cells))
        rows.append((no, {h: c.strip() for h, c in zip(header, cells)}))
    return rows, data_source, issues


def _parse_date(value: str, row: int, name: str, issues: list[Issue], required: bool = True) -> date | None:
    if not value:
        if required:
            issues.append(Issue(row, name, f"{name} is empty"))
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        issues.append(Issue(row, name, f"{name} '{value}' is not an ISO date (YYYY-MM-DD)"))
        return None


def _parse_number(value: str, row: int, name: str, issues: list[Issue]) -> float | None:
    if not value:
        issues.append(Issue(row, name, f"{name} is empty"))
        return None
    try:
        x = float(value.replace(",", ""))
    except ValueError:
        issues.append(Issue(row, name, f"{name} '{value}' is not a number"))
        return None
    if not math.isfinite(x):
        issues.append(Issue(row, name, f"{name} must be finite"))
        return None
    return x


def _finish(data, issues: list[Issue], data_source: str, rows_read: int, rows_used: int, on_error: str) -> LoadResult:
    if on_error not in ("raise", "skip"):
        raise ValueError("on_error must be 'raise' or 'skip'")
    if on_error == "raise" and any(i.severity == "error" for i in issues):
        raise DataValidationError(issues)
    return LoadResult(data, issues, data_source, rows_read, rows_used)


# --------------------------------------------------------------------------
# Demand
# --------------------------------------------------------------------------
def load_demand_csv(
    source,
    on_error: str = "raise",
    gap_policy: str = "zero",
    drop_partial_edge_weeks: bool = True,
) -> LoadResult:
    """
    Weekly demand series per SKU (weeks start on Monday). Rows are summed, so
    several orders on one day are fine.

    Each SKU runs from its own first week through the last week in the file;
    weeks with no rows inside that span are zero-filled with a warning
    (gap_policy="zero") or rejected (gap_policy="error"). Daily-looking data
    has its incomplete first/last calendar weeks dropped, with a warning.
    """
    if gap_policy not in ("zero", "error"):
        raise ValueError("gap_policy must be 'zero' or 'error'")
    rows, data_source, issues = _read_rows(source, ["date", "units"], ["sku"])
    parsed: list[tuple[str, date, float]] = []
    for no, r in rows:
        d = _parse_date(r["date"], no, "date", issues)
        u = _parse_number(r["units"], no, "units", issues)
        if u is not None and u < 0:
            issues.append(Issue(no, "units", "units must be >= 0"))
            u = None
        if d is not None and u is not None:
            parsed.append((r.get("sku") or "ALL", d, u))

    series: list[DemandSeries] = []
    if parsed:
        all_dates = sorted({d for _, d, _ in parsed})
        by_sku: dict[str, dict[date, float]] = {}
        for sku, d, u in parsed:
            monday = d - timedelta(days=d.weekday())
            by_sku.setdefault(sku, {})
            by_sku[sku][monday] = by_sku[sku].get(monday, 0.0) + u

        gaps = [(b - a).days for a, b in zip(all_dates, all_dates[1:])]
        daily_like = bool(gaps) and float(np.median(gaps)) <= 2
        first_date, last_date = all_dates[0], all_dates[-1]
        first_week = first_date - timedelta(days=first_date.weekday())
        last_week = last_date - timedelta(days=last_date.weekday())
        drop: set[date] = set()
        if drop_partial_edge_weeks and daily_like:
            if first_date.weekday() != 0:
                drop.add(first_week)
            if last_date.weekday() != 6:
                drop.add(last_week)
            if drop:
                issues.append(
                    Issue(None, "date", f"daily data: dropped incomplete edge week(s) {sorted(w.isoformat() for w in drop)}", "warning")
                )
        end_week = last_week if last_week not in drop else last_week - timedelta(days=7)

        for sku in sorted(by_sku):
            weeks = {w: v for w, v in by_sku[sku].items() if w not in drop}
            if not weeks:
                continue
            start = min(weeks)
            n = (end_week - start).days // 7 + 1
            if n < 1:
                continue
            units = np.zeros(n)
            seen = 0
            for w, v in weeks.items():
                idx = (w - start).days // 7
                if 0 <= idx < n:
                    units[idx] = v
                    seen += 1
            missing = n - seen
            if missing:
                msg = f"{sku}: {missing} week(s) without rows between {start} and {end_week}"
                if gap_policy == "error":
                    issues.append(Issue(None, "date", msg + " (gap_policy=error)"))
                else:
                    issues.append(Issue(None, "date", msg + ", filled with 0 units", "warning"))
            series.append(DemandSeries(sku, start, units, 7, data_source))
        if not series:
            issues.append(Issue(None, None, "no usable demand weeks after cleaning"))
    return _finish(series, issues, data_source, len(rows), len(parsed), on_error)


# --------------------------------------------------------------------------
# Invoices and payables
# --------------------------------------------------------------------------
def load_invoices_csv(source, on_error: str = "raise") -> LoadResult:
    rows, data_source, issues = _read_rows(
        source, ["invoice_id", "customer", "issue_date", "due_date", "amount"], ["paid_date"]
    )
    out: list[Invoice] = []
    seen: set[str] = set()
    for no, r in rows:
        before = len(issues)
        inv_id, cust = r["invoice_id"], r["customer"]
        if not inv_id:
            issues.append(Issue(no, "invoice_id", "invoice_id is empty"))
        elif inv_id in seen:
            issues.append(Issue(no, "invoice_id", f"duplicate invoice_id '{inv_id}'"))
        if not cust:
            issues.append(Issue(no, "customer", "customer is empty"))
        issue = _parse_date(r["issue_date"], no, "issue_date", issues)
        due = _parse_date(r["due_date"], no, "due_date", issues)
        paid = _parse_date(r.get("paid_date", ""), no, "paid_date", issues, required=False)
        amount = _parse_number(r["amount"], no, "amount", issues)
        if amount is not None and amount <= 0:
            issues.append(Issue(no, "amount", "amount must be > 0 (credit notes are not supported)"))
        if issue and due and due < issue:
            issues.append(Issue(no, "due_date", "due_date is before issue_date"))
        if issue and paid and paid < issue:
            issues.append(Issue(no, "paid_date", "paid_date is before issue_date"))
        if len(issues) == before and inv_id:
            seen.add(inv_id)
            out.append(Invoice(inv_id, cust, issue, due, amount, paid))  # type: ignore[arg-type]
    if not out and not any(i.severity == "error" for i in issues):
        issues.append(Issue(None, None, "no invoices in file"))
    return _finish(out, issues, data_source, len(rows), len(out), on_error)


def load_payables_csv(source, on_error: str = "raise") -> LoadResult:
    rows, data_source, issues = _read_rows(source, ["due_date", "amount"], ["description", "payable_id"])
    out: list[Payable] = []
    for no, r in rows:
        before = len(issues)
        due = _parse_date(r["due_date"], no, "due_date", issues)
        amount = _parse_number(r["amount"], no, "amount", issues)
        if amount is not None and amount <= 0:
            issues.append(Issue(no, "amount", "amount must be > 0"))
        if len(issues) == before:
            out.append(Payable(due, amount, r.get("description", ""), r.get("payable_id", "")))  # type: ignore[arg-type]
    return _finish(out, issues, data_source, len(rows), len(out), on_error)


def from_text(source: str) -> io.StringIO:
    """Helper for tests and callers holding CSV text."""
    return io.StringIO(source)
