from datetime import date, timedelta

import numpy as np

from hub.forecasting.sample_data import (
    DEFAULT_AS_OF,
    generate_demand,
    generate_invoices,
    generate_payables,
)


def test_demand_is_deterministic_and_seed_dependent():
    a, b = generate_demand(), generate_demand()
    assert all(np.array_equal(x.units, y.units) for x, y in zip(a, b))
    c = generate_demand(seed=99)
    assert not np.array_equal(a[0].units, c[0].units)


def test_demand_shape_and_labels():
    series = generate_demand()
    assert len(series) == 5
    for s in series:
        assert s.data_source == "synthetic"
        assert s.start.weekday() == 0
        assert len(s) == 156
        assert (s.units >= 0).all()
        assert np.array_equal(s.units, np.round(s.units))


def test_random_walk_series_does_not_hit_zero():
    rw = next(s for s in generate_demand() if s.sku == "SKU-RW")
    assert (rw.units > 0).all()


def test_invoices_are_deterministic_and_consistent():
    a, b = generate_invoices(), generate_invoices()
    assert a == b
    assert 600 < len(a) < 1300
    assert len({i.invoice_id for i in a}) == len(a)
    for i in a:
        assert i.due_date > i.issue_date
        assert i.issue_date <= DEFAULT_AS_OF
        assert i.paid_date is None or i.paid_date <= DEFAULT_AS_OF
        assert i.amount > 0
    assert sum(1 for i in a if i.paid_date is None) > 10  # there is an open book to analyse


def test_customers_have_distinct_true_late_rates():
    inv = generate_invoices(months=48)
    by = {}
    for i in inv:
        if i.paid_date is not None:
            by.setdefault(i.customer, []).append(i.paid_date > i.due_date)
    rates = {c: sum(v) / len(v) for c, v in by.items()}
    assert rates["Customer 01"] < 0.15 < 0.6 < rates["Customer 12"]


def test_payables_are_future_dated_and_cover_the_pattern():
    p = generate_payables()
    assert all(DEFAULT_AS_OF < x.due_date <= DEFAULT_AS_OF + timedelta(days=90) for x in p)
    kinds = {x.description for x in p}
    assert kinds == {"Rent", "Payroll", "Supplier bills"}
    assert generate_payables() == p
