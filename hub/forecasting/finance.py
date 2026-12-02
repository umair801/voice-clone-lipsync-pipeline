"""
Accounts receivable analytics: aging, DSO, late-payment risk, cash projection.

Everything here is computed from the invoices passed in. Nothing is
estimated from outside data.

Known limits, also repeated in report caveats:
  * Payment-delay history is censored: invoices still unpaid are known to be
    late but their final delay is unknown, so delay samples come only from
    paid invoices and understate long delays.
  * Write-offs and disputes are not modelled; every open invoice is assumed
    to be paid eventually, and if no history supports a payment date the
    amount is reported as "unprojected" instead of being guessed.
  * Late-payment risk is a smoothed per-customer rate. Its quality is
    measured by `evaluate_late_risk` on a time split, against a base-rate
    baseline, and should be read from that evaluation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np

from .types import DATA_SOURCE_SYNTHETIC, Invoice, Payable

AGING_BUCKETS = ("current", "1-30", "31-60", "61-90", "90+")
PRIOR_STRENGTH = 3.0  # pseudo-observations pulling a customer toward the overall late rate
RISK_BANDS = ((0.25, "low"), (0.5, "medium"), (1.01, "high"))


def _is_open(inv: Invoice, as_of: date) -> bool:
    return inv.issue_date <= as_of and (inv.paid_date is None or inv.paid_date > as_of)


def open_invoices(invoices: list[Invoice], as_of: date) -> list[Invoice]:
    return [i for i in invoices if _is_open(i, as_of)]


def _bucket(days_past_due: int) -> str:
    if days_past_due <= 0:
        return "current"
    if days_past_due <= 30:
        return "1-30"
    if days_past_due <= 60:
        return "31-60"
    if days_past_due <= 90:
        return "61-90"
    return "90+"


def aging(invoices: list[Invoice], as_of: date) -> dict:
    buckets = {b: {"count": 0, "amount": 0.0} for b in AGING_BUCKETS}
    by_customer: dict[str, float] = {}
    for inv in open_invoices(invoices, as_of):
        b = _bucket((as_of - inv.due_date).days)
        buckets[b]["count"] += 1
        buckets[b]["amount"] += inv.amount
        by_customer[inv.customer] = by_customer.get(inv.customer, 0.0) + inv.amount
    total = sum(b["amount"] for b in buckets.values())
    overdue = total - buckets["current"]["amount"]
    top = sorted(by_customer.items(), key=lambda kv: -kv[1])[:5]
    return {
        "as_of": as_of.isoformat(),
        "buckets": {k: {"count": v["count"], "amount": round(v["amount"], 2)} for k, v in buckets.items()},
        "total_outstanding": round(total, 2),
        "total_overdue": round(overdue, 2),
        "overdue_share": (overdue / total) if total > 0 else None,
        "top_customers_by_outstanding": [{"customer": c, "amount": round(a, 2)} for c, a in top],
    }


def dso(invoices: list[Invoice], as_of: date, window_days: int = 90) -> float | None:
    """Days sales outstanding: outstanding AR / credit sales in the window * window days."""
    start = as_of - timedelta(days=window_days)
    sales = sum(i.amount for i in invoices if start < i.issue_date <= as_of)
    if sales <= 0:
        return None
    ar = sum(i.amount for i in open_invoices(invoices, as_of))
    return float(ar / sales * window_days)


# --------------------------------------------------------------------------
# Payment behaviour
# --------------------------------------------------------------------------
@dataclass
class CustomerProfile:
    customer: str
    n_invoices: int  # invoices with a known on-time/late label
    n_late: int
    late_rate: float  # smoothed toward the overall rate
    delays: list[int]  # days after due date, paid invoices only (negative = early)


@dataclass
class PaymentProfiles:
    as_of: date
    overall_late_rate: float | None
    overall_delays: list[int]
    customers: dict[str, CustomerProfile]


def _late_label(inv: Invoice, as_of: date) -> bool | None:
    """
    Outcome known at `as_of`: True if paid after the due date, False if paid on
    time, None if not yet resolved.

    Only invoices already past their due date are labelled. Counting
    not-yet-due invoices that happen to be paid early would bias every rate
    toward "on time", because the late ones are not visible yet.
    """
    if inv.issue_date > as_of or inv.due_date >= as_of:
        return None
    if inv.paid_date is not None and inv.paid_date <= as_of:
        return inv.paid_date > inv.due_date
    return True


def build_profiles(invoices: list[Invoice], as_of: date) -> PaymentProfiles:
    """Per-customer payment behaviour using only what is known at `as_of`."""
    labelled: dict[str, list[bool]] = {}
    delays: dict[str, list[int]] = {}
    for inv in invoices:
        label = _late_label(inv, as_of)
        if label is None:
            continue
        labelled.setdefault(inv.customer, []).append(label)
        if inv.paid_date is not None and inv.paid_date <= as_of:
            delays.setdefault(inv.customer, []).append((inv.paid_date - inv.due_date).days)

    all_labels = [x for v in labelled.values() for x in v]
    overall = (sum(all_labels) / len(all_labels)) if all_labels else None
    overall_delays = [d for v in delays.values() for d in v]

    customers: dict[str, CustomerProfile] = {}
    for c, labels in labelled.items():
        n, late = len(labels), sum(labels)
        prior = overall if overall is not None else 0.0
        customers[c] = CustomerProfile(
            customer=c,
            n_invoices=n,
            n_late=late,
            late_rate=(late + PRIOR_STRENGTH * prior) / (n + PRIOR_STRENGTH),
            delays=delays.get(c, []),
        )
    return PaymentProfiles(as_of, overall, overall_delays, customers)


def _band(p: float) -> str:
    for limit, name in RISK_BANDS:
        if p < limit:
            return name
    return "high"


def late_payment_risk(invoices: list[Invoice], as_of: date, profiles: PaymentProfiles | None = None) -> list[dict]:
    """Risk that each open invoice is paid after its due date."""
    profiles = profiles or build_profiles(invoices, as_of)
    out = []
    for inv in open_invoices(invoices, as_of):
        days_overdue = (as_of - inv.due_date).days
        prof = profiles.customers.get(inv.customer)
        if days_overdue > 0:
            p, basis = 1.0, "already_overdue"
        elif prof is not None:
            p, basis = prof.late_rate, f"customer_history_{prof.n_invoices}_invoices"
        elif profiles.overall_late_rate is not None:
            p, basis = profiles.overall_late_rate, "overall_rate_no_customer_history"
        else:
            p, basis = None, "no_history"
        out.append(
            {
                "invoice_id": inv.invoice_id,
                "customer": inv.customer,
                "amount": round(inv.amount, 2),
                "due_date": inv.due_date.isoformat(),
                "days_overdue": max(days_overdue, 0),
                "probability_late": p,
                "risk_band": None if p is None else ("overdue" if days_overdue > 0 else _band(p)),
                "basis": basis,
            }
        )
    out.sort(key=lambda r: (-(r["probability_late"] or 0.0), -r["amount"]))
    return out


def _auc(scores: np.ndarray, labels: np.ndarray) -> float | None:
    """Area under the ROC curve via tie-averaged ranks (Mann-Whitney U)."""
    n_pos = int((labels == 1).sum())
    n_neg = int((labels == 0).sum())
    if n_pos == 0 or n_neg == 0:
        return None
    order = np.argsort(scores, kind="mergesort")
    ranks = np.empty(scores.size)
    ranks[order] = np.arange(1, scores.size + 1)
    _, inverse, counts = np.unique(scores, return_inverse=True, return_counts=True)
    avg = np.bincount(inverse, weights=ranks) / counts
    rank_pos = avg[inverse][labels == 1].sum()
    return float((rank_pos - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def evaluate_late_risk(invoices: list[Invoice], as_of: date, test_days: int | None = None) -> dict:
    """
    Time-split check of the late-payment model.

    Profiles are built from what was known at `split = as_of - test_days`
    (default: the most recent 25% of the invoice history, at least 60 days).
    The test set is every invoice issued after the split whose outcome is known
    at `as_of` (paid, or already past its due date and unpaid). Those labels are
    exact, so the test set has no censoring bias in its labels.
    Compared against predicting the single overall late rate for everyone.
    """
    if not invoices:
        return {"evaluated": False, "reason": "no invoices", "n_test": 0, "warnings": []}
    if test_days is None:
        span = (as_of - min(i.issue_date for i in invoices)).days
        test_days = max(60, int(span * 0.25))
    split = as_of - timedelta(days=test_days)
    profiles = build_profiles(invoices, split)
    test = [i for i in invoices if i.issue_date > split and _late_label(i, as_of) is not None]
    warnings: list[str] = []
    if profiles.overall_late_rate is None or not test:
        return {
            "evaluated": False,
            "reason": "not enough history before the split or no test invoices",
            "n_test": len(test),
            "warnings": warnings,
        }
    labels = np.array([1 if _late_label(i, as_of) else 0 for i in test], dtype=float)
    model_p = np.array(
        [
            profiles.customers[i.customer].late_rate if i.customer in profiles.customers else profiles.overall_late_rate
            for i in test
        ]
    )
    base_p = np.full(len(test), profiles.overall_late_rate)
    brier_model = float(np.mean((model_p - labels) ** 2))
    brier_base = float(np.mean((base_p - labels) ** 2))
    if len(test) < 30:
        warnings.append(f"Only {len(test)} test invoices; the comparison is weak.")
    if labels.min() == labels.max():
        warnings.append("All test invoices have the same outcome; AUC is undefined.")
    return {
        "evaluated": True,
        "split_date": split.isoformat(),
        "test_days": test_days,
        "n_train_customers": len(profiles.customers),
        "n_test": len(test),
        "test_late_share": float(labels.mean()),
        "brier_model": brier_model,
        "brier_base_rate": brier_base,
        "brier_improvement_pct": float((brier_base - brier_model) / brier_base * 100.0) if brier_base > 0 else None,
        "auc": _auc(model_p, labels),
        "beats_base_rate": bool(brier_model < brier_base),
        "warnings": warnings,
    }


# --------------------------------------------------------------------------
# Weekly cash projection
# --------------------------------------------------------------------------
def _delay_samples(inv: Invoice, profiles: PaymentProfiles) -> tuple[np.ndarray, np.ndarray]:
    """Weighted historical delays: the customer's own, blended with the overall pool as a prior."""
    prof = profiles.customers.get(inv.customer)
    own = prof.delays if prof else []
    pool = profiles.overall_delays
    vals, w = [], []
    for d in own:
        vals.append(d)
        w.append(1.0)
    if pool:
        weight = PRIOR_STRENGTH / len(pool) if own else 1.0
        for d in pool:
            vals.append(d)
            w.append(weight)
    return np.array(vals, dtype=float), np.array(w, dtype=float)


def cash_projection(
    invoices: list[Invoice],
    payables: list[Payable],
    opening_balance: float,
    as_of: date,
    weeks: int = 8,
    collection_slip_days: int = 0,
    profiles: PaymentProfiles | None = None,
) -> dict:
    """
    Expected weekly cash position.

    Each open invoice is spread over the dates implied by that customer's own
    historical payment delays (blended with the overall pool), conditional on
    the invoice still being unpaid today. Week i covers days 7i+1 to 7i+7
    after `as_of`. `collection_slip_days` shifts every collection later and
    is a stress scenario, not a forecast.

    Conservation: collections in horizon + beyond horizon + unprojected equals
    total open receivables.
    """
    if weeks < 1:
        raise ValueError("weeks must be >= 1")
    profiles = profiles or build_profiles(invoices, as_of)
    inflow = np.zeros(weeks)
    beyond = 0.0
    unprojected = 0.0
    unprojected_ids: list[str] = []

    for inv in open_invoices(invoices, as_of):
        vals, w = _delay_samples(inv, profiles)
        days_late_now = (as_of - inv.due_date).days
        keep = vals > days_late_now if vals.size else np.array([], dtype=bool)
        if vals.size == 0 or not keep.any():
            unprojected += inv.amount
            unprojected_ids.append(inv.invoice_id)
            continue
        vals, w = vals[keep], w[keep]
        w = w / w.sum()
        for d, wt in zip(vals, w):
            pay_date = inv.due_date + timedelta(days=int(d) + collection_slip_days)
            offset = (pay_date - as_of).days  # >= 1 for any kept sample when slip >= 0
            wk = (max(offset, 1) - 1) // 7
            if wk < weeks:
                inflow[wk] += inv.amount * wt
            else:
                beyond += inv.amount * wt

    outflow = np.zeros(weeks)
    overdue_payables = 0.0
    for p in payables:
        offset = (p.due_date - as_of).days
        if offset <= 0:
            outflow[0] += p.amount
            overdue_payables += p.amount
        elif (offset - 1) // 7 < weeks:
            outflow[(offset - 1) // 7] += p.amount

    balance = opening_balance
    rows = []
    first_negative = None
    lowest = opening_balance
    for i in range(weeks):
        balance = balance + inflow[i] - outflow[i]
        lowest = min(lowest, balance)
        if balance < 0 and first_negative is None:
            first_negative = i
        rows.append(
            {
                "week": i + 1,
                "start": (as_of + timedelta(days=7 * i + 1)).isoformat(),
                "end": (as_of + timedelta(days=7 * i + 7)).isoformat(),
                "expected_collections": round(float(inflow[i]), 2),
                "scheduled_payables": round(float(outflow[i]), 2),
                "net": round(float(inflow[i] - outflow[i]), 2),
                "closing_balance": round(float(balance), 2),
            }
        )
    total_open = sum(i.amount for i in open_invoices(invoices, as_of))
    return {
        "as_of": as_of.isoformat(),
        "opening_balance": opening_balance,
        "collection_slip_days": collection_slip_days,
        "weeks": rows,
        "summary": {
            "total_open_receivables": round(total_open, 2),
            "collections_in_horizon": round(float(inflow.sum()), 2),
            "collections_beyond_horizon": round(float(beyond), 2),
            "unprojected": round(float(unprojected), 2),
            "unprojected_invoice_count": len(unprojected_ids),
            "scheduled_payables_in_horizon": round(float(outflow.sum()), 2),
            "overdue_payables_assumed_paid_week_1": round(overdue_payables, 2),
            "lowest_closing_balance": round(float(lowest), 2),
            "first_week_below_zero": None if first_negative is None else first_negative + 1,
        },
        "assumptions": [
            "Collections follow each customer's historical payment delays; no write-offs or disputes are modelled.",
            "Delay history comes from paid invoices only, so long delays are under-represented.",
            "Receivables with no usable payment history are listed as unprojected, not guessed.",
            "Payables are the open items supplied; overdue ones are assumed paid in week 1. Nothing else is forecast.",
            "This is an expected-value projection with no confidence interval; use the slip scenario to stress it.",
        ],
    }


def finance_report(
    invoices: list[Invoice],
    payables: list[Payable],
    opening_balance: float,
    as_of: date,
    weeks: int = 8,
    stress_slip_days: int = 14,
    data_source: str = "user_data",
) -> dict:
    profiles = build_profiles(invoices, as_of)
    caveats = [
        "Late-payment risk and the cash projection are statistical estimates from this invoice history.",
        "Check the risk evaluation block: it says whether the model beat a naive base rate on a time split.",
    ]
    if data_source == DATA_SOURCE_SYNTHETIC:
        caveats.insert(0, "SYNTHETIC DATA: figures demonstrate the method only and say nothing about a real ledger.")
    return {
        "data_source": data_source,
        "as_of": as_of.isoformat(),
        "n_invoices": len(invoices),
        "aging": aging(invoices, as_of),
        "dso_90d": dso(invoices, as_of, 90),
        "late_risk_evaluation": evaluate_late_risk(invoices, as_of),
        "late_risk_open_invoices": late_payment_risk(invoices, as_of, profiles),
        "cash_projection": cash_projection(invoices, payables, opening_balance, as_of, weeks, 0, profiles),
        "cash_projection_stress": cash_projection(
            invoices, payables, opening_balance, as_of, weeks, stress_slip_days, profiles
        ),
        "caveats": caveats,
    }
