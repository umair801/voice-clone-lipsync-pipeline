import json

import numpy as np
import pytest

from hub.forecasting.sample_data import generate_demand
from hub.forecasting.service import analyze_demand, analyze_series, calibrate_intervals
from hub.forecasting.types import DATA_SOURCE_USER, DemandSeries
from datetime import date


@pytest.fixture(scope="module")
def reports():
    return {r["sku"]: r for r in analyze_demand(generate_demand())["skus"]}


def test_seasonal_sku_beats_naive_on_heldout_origins(reports):
    r = reports["SKU-SEASONAL"]
    assert r["backtest"]["clean_holdout"]
    assert r["selected_model"] in ("holt_winters", "seasonal_naive")
    assert r["beats_naive_baseline"]
    assert r["improvement_vs_naive_pct"] > 20


def test_random_walk_gets_no_false_claim(reports):
    r = reports["SKU-RW"]
    assert not r["beats_naive_baseline"]
    assert "beat" in r["claim"].lower() or "did not" in r["claim"].lower()


def test_intermittent_sku_is_flagged_and_not_claimed(reports):
    r = reports["SKU-INT"]
    assert not r["beats_naive_baseline"]
    assert "Intermittent" in r["claim"]
    assert any("intermittent" in w.lower() for w in r["warnings"])


def test_claim_numbers_come_from_the_backtest_fields(reports):
    r = reports["SKU-SEASONAL"]
    w_sel, w_naive = r["selected_holdout"]["wape"], r["baseline_naive"]["wape"]
    assert r["improvement_vs_naive_pct"] == pytest.approx((w_naive - w_sel) / w_naive * 100)
    assert f"{r['improvement_vs_naive_pct']:.1f}%" in r["claim"]


def test_forecast_rows_and_intervals_are_ordered(reports):
    for r in reports.values():
        assert len(r["forecast"]) == r["horizon"]
        for row in r["forecast"]:
            assert row["lower"] is not None
            assert 0 <= row["lower"] <= row["point"] <= row["upper"] or row["point"] == 0


def test_holdout_coverage_reported_and_in_range(reports):
    for r in reports.values():
        cov = r["interval"]["holdout_coverage"]
        assert cov is not None and 0.0 <= cov <= 1.0


def test_report_is_json_serialisable_and_labelled_synthetic():
    data = analyze_demand(generate_demand(n_weeks=80))
    json.dumps(data)  # no numpy types may leak through
    assert data["data_source"] == "synthetic"
    assert data["caveats"][0].startswith("SYNTHETIC DATA")


def test_short_history_is_marked_indicative_not_validated():
    y = 100 + np.random.default_rng(3).normal(0, 5, 30)
    r = analyze_series(DemandSeries("S", date(2026, 1, 5), y, 7, DATA_SOURCE_USER))
    assert not r["backtest"]["clean_holdout"]
    assert not r["beats_naive_baseline"]
    assert any("indicative" in w for w in r["warnings"])
    assert any("seasonality" in w for w in r["warnings"])


def test_unanalysable_sku_is_reported_not_dropped():
    good = DemandSeries("G", date(2026, 1, 5), 100 + np.arange(40.0), 7, DATA_SOURCE_USER)
    bad = DemandSeries("B", date(2026, 1, 5), np.array([1.0, 2.0, 3.0]), 7, DATA_SOURCE_USER)
    out = analyze_demand([good, bad])
    assert [f["sku"] for f in out["failed"]] == ["B"]
    assert out["portfolio"]["n_failed"] == 1
    assert out["data_source"] == DATA_SOURCE_USER


def test_analysis_is_deterministic():
    s = generate_demand(n_weeks=80)[1]
    a, b = analyze_series(s), analyze_series(s)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_calibrate_intervals_methods():
    rng = np.random.default_rng(0)
    many = rng.normal(0, 10, (40, 4))
    out = calibrate_intervals(many, 0.8)
    assert {o["method"] for o in out} == {"empirical_quantile"}
    assert all(o["lower"] < 0 < o["upper"] for o in out)

    few = rng.normal(0, 10, (5, 4))
    out = calibrate_intervals(few, 0.8)
    assert {o["method"] for o in out} == {"normal_scaled"}
    widths = [o["upper"] - o["lower"] for o in out]
    assert widths == sorted(widths)

    assert calibrate_intervals(rng.normal(0, 1, (2, 4)), 0.8) == [None] * 4
