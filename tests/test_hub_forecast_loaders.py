import io
from datetime import date

import numpy as np
import pytest

from hub.forecasting.loaders import (
    DataValidationError,
    from_text,
    load_demand_csv,
    load_invoices_csv,
    load_payables_csv,
)
from hub.forecasting.sample_data import generate_demand, generate_invoices, generate_payables, write_sample_csvs


def test_weekly_demand_two_skus():
    csv = "date,sku,units\n2026-01-05,A,10\n2026-01-12,A,12\n2026-01-19,A,9\n2026-01-05,B,3\n2026-01-12,B,4\n2026-01-19,B,5\n"
    res = load_demand_csv(from_text(csv))
    assert [s.sku for s in res.data] == ["A", "B"]
    assert res.data[0].units.tolist() == [10, 12, 9]
    assert res.data[0].start == date(2026, 1, 5)
    assert res.data_source == "user_data"
    assert res.rows_read == 6


def test_daily_data_is_summed_and_partial_edge_weeks_dropped():
    rows = ["date,units"]
    d = date(2026, 1, 7)  # a Wednesday
    while d <= date(2026, 2, 1):  # ends on a Sunday
        rows.append(f"{d.isoformat()},1")
        d = date.fromordinal(d.toordinal() + 1)
    res = load_demand_csv(from_text("\n".join(rows)))
    s = res.data[0]
    assert s.sku == "ALL"
    assert s.start == date(2026, 1, 12)
    assert s.units.tolist() == [7, 7, 7]
    assert any("incomplete edge week" in i.message for i in res.issues)


def test_gaps_zero_filled_with_warning_or_rejected():
    csv = "date,sku,units\n2026-01-05,A,5\n2026-01-26,A,7\n"
    res = load_demand_csv(from_text(csv))
    assert res.data[0].units.tolist() == [5, 0, 0, 7]
    assert any(i.severity == "warning" and "filled with 0" in i.message for i in res.issues)
    with pytest.raises(DataValidationError):
        load_demand_csv(from_text(csv), gap_policy="error")


def test_demand_validation_errors_carry_row_numbers():
    csv = "date,units\n2026-01-05,10\nnot-a-date,5\n2026-01-12,-3\n2026-01-19,abc\n"
    with pytest.raises(DataValidationError) as exc:
        load_demand_csv(from_text(csv))
    rows = {(i.row, i.field) for i in exc.value.issues if i.severity == "error"}
    assert rows == {(3, "date"), (4, "units"), (5, "units")}
    assert "row 3" in str(exc.value)


def test_skip_mode_keeps_good_rows_and_reports_bad_ones():
    csv = "date,units\n2026-01-05,10\nbad,5\n2026-01-12,7\n"
    res = load_demand_csv(from_text(csv), on_error="skip")
    assert res.data[0].units.tolist() == [10, 7]
    assert [i.row for i in res.issues if i.severity == "error"] == [3]


def test_missing_required_column_and_empty_file():
    with pytest.raises(DataValidationError, match="missing required column"):
        load_demand_csv(from_text("date,qty\n2026-01-05,3\n"))
    with pytest.raises(DataValidationError, match="no data"):
        load_demand_csv(from_text("# only a comment\n"))


def test_unknown_column_warns_and_bytes_with_bom_are_accepted():
    raw = "﻿date,units,note\n2026-01-05,4,hello\n".encode("utf-8")
    res = load_demand_csv(raw)
    assert res.data[0].units.tolist() == [4]
    assert any(i.severity == "warning" and i.field == "note" for i in res.issues)


def test_synthetic_marker_sets_data_source():
    csv = "# SYNTHETIC DATA made up\ndate,units\n2026-01-05,4\n"
    res = load_demand_csv(from_text(csv))
    assert res.data_source == "synthetic"
    assert res.data[0].data_source == "synthetic"


def test_invoices_valid_and_paid_date_optional():
    csv = (
        "invoice_id,customer,issue_date,due_date,amount,paid_date\n"
        'I1,Acme,2026-01-01,2026-01-31,"1,200.50",2026-02-03\n'
        "I2,Acme,2026-02-01,2026-03-03,800,\n"
    )
    res = load_invoices_csv(from_text(csv))
    a, b = res.data
    assert a.amount == 1200.5 and a.paid_date == date(2026, 2, 3)
    assert b.paid_date is None


def test_invoice_validation_rules():
    csv = (
        "invoice_id,customer,issue_date,due_date,amount,paid_date\n"
        "I1,Acme,2026-01-01,2026-01-31,100,\n"
        "I1,Acme,2026-01-01,2026-01-31,100,\n"          # duplicate id (row 3)
        "I3,Acme,2026-02-10,2026-02-01,100,\n"          # due before issue (row 4)
        "I4,Acme,2026-02-01,2026-03-01,0,\n"            # zero amount (row 5)
        "I5,Acme,2026-02-01,2026-03-01,50,2026-01-01\n"  # paid before issue (row 6)
        "I6,,2026-02-01,2026-03-01,50,\n"               # no customer (row 7)
    )
    with pytest.raises(DataValidationError) as exc:
        load_invoices_csv(from_text(csv))
    assert sorted(i.row for i in exc.value.issues if i.severity == "error") == [3, 4, 5, 6, 7]


def test_payables_loader():
    csv = "due_date,amount,description\n2026-07-01,9000,Rent\n2026-07-15,38000,Payroll\n"
    res = load_payables_csv(from_text(csv))
    assert [p.description for p in res.data] == ["Rent", "Payroll"]
    with pytest.raises(DataValidationError):
        load_payables_csv(from_text("due_date,amount\n2026-07-01,-5\n"))


def test_sample_csvs_round_trip_through_the_loaders(tmp_path):
    paths = write_sample_csvs(tmp_path)
    demand = load_demand_csv(paths["demand"])
    invoices = load_invoices_csv(paths["invoices"])
    payables = load_payables_csv(paths["payables"])
    assert demand.data_source == invoices.data_source == payables.data_source == "synthetic"
    assert "SYNTHETIC" in paths["readme"].read_text()

    original = {s.sku: s for s in generate_demand()}
    for s in demand.data:
        assert np.array_equal(s.units, original[s.sku].units)
        assert s.start == original[s.sku].start
    assert len(invoices.data) == len(generate_invoices())
    assert len(payables.data) == len(generate_payables())
    open_loaded = sum(1 for i in invoices.data if i.paid_date is None)
    open_gen = sum(1 for i in generate_invoices() if i.paid_date is None)
    assert open_loaded == open_gen
