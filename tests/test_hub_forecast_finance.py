from datetime import date, timedelta

import numpy as np
import pytest

from hub.forecasting.finance import (
    _auc,
    _late_label,
    aging,
    build_profiles,
    cash_projection,
    dso,
    evaluate_late_risk,
    finance_report,
    late_payment_risk,
)
from hub.forecasting.sample_data import generate_invoices, generate_payables
from hub.forecasting.types import Invoice, Payable

AS_OF = date(2026, 6, 30)


def inv(i, cust, due_offset, amount, paid_offset=None, issue_days_before_due=30):
    due = AS_OF + timedelta(days=due_offset)
    paid = None if paid_offset is None else AS_OF + timedelta(days=paid_offset)
    return Invoice(i, cust, due - timedelta(days=issue_days_before_due), due, float(amount), paid)


def test_aging_buckets_by_hand():
    invoices = [
        inv("a", "A", +15, 1000),          # current
        inv("b", "A", -10, 2000),          # 1-30
        inv("c", "B", -46, 500),           # 31-60
        inv("d", "B", -75, 300),           # 61-90
        inv("e", "C", -120, 100),          # 90+
        inv("f", "C", -10, 999, paid_offset=-2),   # paid before as_of: not open
        inv("g", "C", -10, 700, paid_offset=+5),   # paid after as_of: still open today
        inv("h", "C", +40, 888, issue_days_before_due=-5),  # issued after as_of: ignored
    ]
    out = aging(invoices, AS_OF)
    b = out["buckets"]
    assert b["current"] == {"count": 1, "amount": 1000.0}
    assert b["1-30"] == {"count": 2, "amount": 2700.0}
    assert b["31-60"]["amount"] == 500.0
    assert b["61-90"]["amount"] == 300.0
    assert b["90+"]["amount"] == 100.0
    assert out["total_outstanding"] == 4600.0
    assert out["total_overdue"] == 3600.0
    assert out["overdue_share"] == pytest.approx(3600 / 4600)
    assert out["top_customers_by_outstanding"][0]["customer"] == "A"


def test_dso_by_hand():
    invoices = [
        inv("a", "A", +10, 20000, issue_days_before_due=20),   # issued 10 days ago, open
        inv("b", "A", -30, 70000, paid_offset=-5, issue_days_before_due=30),  # issued 60 days ago, paid
        inv("c", "A", -200, 5000, paid_offset=-150),           # outside the 90 day window
    ]
    # open AR = 20000, sales in window = 90000 -> 20000 / 90000 * 90 = 20
    assert dso(invoices, AS_OF, 90) == pytest.approx(20.0)
    assert dso([], AS_OF) is None


def test_label_ignores_not_yet_due_invoices_even_if_paid_early():
    early_paid = inv("a", "A", +10, 100, paid_offset=-3)
    assert _late_label(early_paid, AS_OF) is None
    on_time = inv("b", "A", -10, 100, paid_offset=-12)
    late_paid = inv("c", "A", -10, 100, paid_offset=-4)
    unpaid_overdue = inv("d", "A", -10, 100)
    paid_after_as_of = inv("e", "A", -10, 100, paid_offset=+3)
    assert _late_label(on_time, AS_OF) is False
    assert _late_label(late_paid, AS_OF) is True
    assert _late_label(unpaid_overdue, AS_OF) is True
    assert _late_label(paid_after_as_of, AS_OF) is True


def test_profile_smoothing_matches_formula():
    history = [inv(f"x{i}", "X", -40 - i, 100, paid_offset=-30 - i) for i in range(4)]       # 4 late
    history += [inv(f"y{i}", "Y", -40 - i, 100, paid_offset=-50 - i) for i in range(4)]      # 4 on time
    p = build_profiles(history, AS_OF)
    assert p.overall_late_rate == 0.5
    assert p.customers["X"].late_rate == pytest.approx((4 + 3 * 0.5) / (4 + 3))
    assert p.customers["Y"].late_rate == pytest.approx((0 + 3 * 0.5) / (4 + 3))


def test_late_risk_overdue_known_and_unknown_customers():
    history = [inv(f"x{i}", "X", -40 - i, 100, paid_offset=-30 - i) for i in range(4)]
    history += [inv(f"y{i}", "Y", -40 - i, 100, paid_offset=-50 - i) for i in range(4)]
    open_ = [
        inv("o1", "X", +5, 500),      # not due, late-prone customer
        inv("o2", "X", -3, 700),      # already overdue
        inv("o3", "NEW", +5, 300),    # no customer history
    ]
    risks = {r["invoice_id"]: r for r in late_payment_risk(history + open_, AS_OF)}
    assert risks["o2"]["probability_late"] == 1.0 and risks["o2"]["risk_band"] == "overdue"
    # o2 is itself a known-late observation for X: X has 5 late of 5, overall is 5 late of 9.
    overall = 5 / 9
    assert risks["o1"]["probability_late"] == pytest.approx((5 + 3 * overall) / (5 + 3))
    assert risks["o1"]["risk_band"] == "high"
    assert risks["o3"]["basis"] == "overall_rate_no_customer_history"
    assert risks["o3"]["probability_late"] == pytest.approx(overall)


def test_auc_known_values():
    assert _auc(np.array([0.9, 0.8, 0.2, 0.1]), np.array([1, 1, 0, 0])) == 1.0
    assert _auc(np.array([0.1, 0.2, 0.8, 0.9]), np.array([1, 1, 0, 0])) == 0.0
    assert _auc(np.array([0.5, 0.5, 0.5, 0.5]), np.array([1, 0, 1, 0])) == 0.5
    assert _auc(np.array([0.1, 0.2]), np.array([1, 1])) is None


def test_late_risk_evaluation_beats_base_rate_on_synthetic_ledger():
    ev = evaluate_late_risk(generate_invoices(), AS_OF)
    assert ev["evaluated"]
    assert ev["n_test"] > 100
    assert ev["beats_base_rate"]
    assert ev["brier_model"] < ev["brier_base_rate"]
    assert ev["auc"] > 0.6


def test_late_risk_evaluation_reports_when_it_cannot_run():
    assert evaluate_late_risk([], AS_OF)["evaluated"] is False
    only_new = [inv("a", "A", +10, 100)]
    assert evaluate_late_risk(only_new, AS_OF)["evaluated"] is False


# --------------------------------------------------------------------------
# Cash projection
# --------------------------------------------------------------------------
def history_for(customer, delays, start_offset=-120):
    out = []
    for k, d in enumerate(delays):
        due = start_offset + k  # offsets relative to AS_OF, all well in the past
        out.append(inv(f"h-{customer}-{k}", customer, due, 100, paid_offset=due + d))
    return out


def test_projection_places_collection_in_the_week_implied_by_history():
    # X always pays 10 days after the due date. Open invoice due in 2 days -> paid in 12 days -> week 2.
    invoices = history_for("X", [10] * 5) + [inv("open", "X", +2, 1000)]
    payables = [Payable(AS_OF + timedelta(days=4), 400.0, "rent")]
    out = cash_projection(invoices, payables, 500.0, AS_OF, weeks=4)
    w = out["weeks"]
    assert [x["expected_collections"] for x in w] == [0.0, 1000.0, 0.0, 0.0]
    assert w[0]["scheduled_payables"] == 400.0
    assert [x["closing_balance"] for x in w] == [100.0, 1100.0, 1100.0, 1100.0]


def test_overdue_invoice_is_conditioned_on_still_being_unpaid():
    # delays seen: 3 and 20. The invoice is 5 days overdue, so a 3-day delay is impossible.
    invoices = history_for("X", [3, 20, 3, 20]) + [inv("open", "X", -5, 1000)]
    out = cash_projection(invoices, [], 0.0, AS_OF, weeks=4)
    collections = [x["expected_collections"] for x in out["weeks"]]
    assert collections == [0.0, 0.0, 1000.0, 0.0]  # due + 20 days = 15 days from now = week 3


def test_no_usable_history_is_unprojected_not_guessed():
    no_history = [inv("open", "NEW", +2, 800)]
    out = cash_projection(no_history, [], 0.0, AS_OF)
    assert out["summary"]["unprojected"] == 800.0
    assert out["summary"]["collections_in_horizon"] == 0.0

    # history only shows 3-day delays but the invoice is already 5 days late
    stuck = history_for("X", [3, 3, 3]) + [inv("open", "X", -5, 600)]
    out = cash_projection(stuck, [], 0.0, AS_OF)
    assert out["summary"]["unprojected"] == 600.0
    assert out["summary"]["unprojected_invoice_count"] == 1


def test_slip_scenario_moves_collections_later():
    invoices = history_for("X", [10] * 5) + [inv("open", "X", +2, 1000)]
    base = cash_projection(invoices, [], 0.0, AS_OF, weeks=4)
    slipped = cash_projection(invoices, [], 0.0, AS_OF, weeks=4, collection_slip_days=7)
    assert [x["expected_collections"] for x in base["weeks"]] == [0.0, 1000.0, 0.0, 0.0]
    assert [x["expected_collections"] for x in slipped["weeks"]] == [0.0, 0.0, 1000.0, 0.0]


def test_overdue_payables_land_in_week_one_and_negative_balance_is_found():
    payables = [Payable(AS_OF - timedelta(days=3), 300.0, "late bill"), Payable(AS_OF + timedelta(days=10), 500.0, "x")]
    out = cash_projection([], payables, 100.0, AS_OF, weeks=3)
    assert out["weeks"][0]["scheduled_payables"] == 300.0
    assert out["summary"]["overdue_payables_assumed_paid_week_1"] == 300.0
    assert out["summary"]["first_week_below_zero"] == 1
    assert out["summary"]["lowest_closing_balance"] == -700.0


def test_collections_are_conserved_on_the_synthetic_ledger():
    invoices = generate_invoices()
    out = cash_projection(invoices, generate_payables(), 60000.0, AS_OF, weeks=8)
    s = out["summary"]
    parts = s["collections_in_horizon"] + s["collections_beyond_horizon"] + s["unprojected"]
    assert parts == pytest.approx(s["total_open_receivables"], abs=0.5)


def test_finance_report_structure_and_synthetic_label():
    rep = finance_report(generate_invoices(), generate_payables(), 60000.0, AS_OF, data_source="synthetic")
    assert rep["caveats"][0].startswith("SYNTHETIC DATA")
    assert rep["cash_projection_stress"]["collection_slip_days"] == 14
    stress_low = rep["cash_projection_stress"]["summary"]["lowest_closing_balance"]
    base_low = rep["cash_projection"]["summary"]["lowest_closing_balance"]
    assert stress_low <= base_low
    assert rep["late_risk_evaluation"]["evaluated"]
    import json

    json.dumps(rep)
