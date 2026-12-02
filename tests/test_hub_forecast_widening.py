"""Interval widening: reaches the target, never hides the raw coverage, never claims independence."""
import numpy as np
import pytest

from hub.forecasting.service import (
    WIDEN_MAX,
    _coverage,
    _scale_offsets,
    analyze_demand,
    calibrate_intervals,
    widen_to_target,
)
from hub.forecasting.sample_data import generate_demand


def offsets_for(sigma, horizon=4):
    return [{"lower": -sigma, "upper": sigma, "method": "empirical_quantile"} for _ in range(horizon)]


def test_no_widening_when_coverage_is_near_target():
    rng = np.random.default_rng(0)
    errs = rng.normal(0, 1, (400, 4))
    off = calibrate_intervals(errs, 0.8)
    f, before, after = widen_to_target(errs, off, 0.8)
    assert f == 1.0 and before == after and before == pytest.approx(0.8, abs=0.02)


def test_widening_reaches_target_with_smallest_grid_factor():
    rng = np.random.default_rng(1)
    errs = rng.normal(0, 2.0, (300, 4))  # true spread is 2x what the offsets assume
    off = offsets_for(1.2816)  # an 80% interval for sigma=1
    f, before, after = widen_to_target(errs, off, 0.8)
    assert before < 0.6 and after >= 0.8 and 1.0 < f <= 3.0
    below = _coverage(errs, _scale_offsets(off, round(f - 0.05, 4)))
    assert below < 0.8  # one grid step narrower would have missed: the factor is the smallest


def test_cap_is_respected_and_shortfall_is_visible():
    errs = np.full((50, 3), 100.0)  # errors far beyond any allowed widening
    f, before, after = widen_to_target(errs, offsets_for(1.0, 3), 0.8)
    assert f == pytest.approx(WIDEN_MAX) and after < 0.8


def test_unknown_coverage_never_widens():
    f, before, after = widen_to_target(np.zeros((5, 3)), [None, None, None], 0.8)
    assert (f, before, after) == (1.0, None, None)


def test_scale_offsets_scales_both_sides_and_keeps_none():
    out = _scale_offsets([{"lower": -2.0, "upper": 4.0, "method": "m"}, None], 1.5)
    assert out[0]["lower"] == -3.0 and out[0]["upper"] == 6.0 and out[1] is None
    same = [{"lower": -1.0, "upper": 1.0, "method": "m"}]
    assert _scale_offsets(same, 1.0) is same


# ------------------------------------------------------ end to end report
@pytest.fixture(scope="module")
def reports():
    return {r["sku"]: r for r in analyze_demand(generate_demand())["skus"]}


def test_undercovered_series_is_widened_and_both_coverages_are_reported(reports):
    r = reports["SKU-SEASONAL"]
    i = r["interval"]
    assert i["holdout_coverage"] < 0.75          # the raw, honest number is still there
    assert i["widening_factor"] > 1.0
    assert i["holdout_coverage_after_widening"] >= i["level"]
    assert "not an independent check" in i["widening_basis"]
    assert any("not an independent check" in w and "widened" in w for w in r["warnings"])


def test_well_calibrated_series_is_left_alone(reports):
    i = reports["SKU-STABLE"]["interval"]
    assert i["widening_factor"] == 1.0 and i["widening_basis"] is None
    assert i["holdout_coverage_after_widening"] == i["holdout_coverage"]
    assert not any("widened" in w for w in reports["SKU-STABLE"]["warnings"])


def test_shipped_width_is_exactly_factor_times_unwidened_width():
    series = generate_demand()
    base = {r["sku"]: r for r in analyze_demand(series)["skus"]}["SKU-SEASONAL"]
    f = base["interval"]["widening_factor"]
    assert f > 1.0
    # Recompute what the intervals would be without widening, from the same errors.
    from hub.forecasting import service as svc
    orig = svc.widen_to_target
    try:
        svc.widen_to_target = lambda e, o, l, tolerance=0.05: (1.0, None, None)
        raw = {r["sku"]: r for r in svc.analyze_demand(series)["skus"]}["SKU-SEASONAL"]
    finally:
        svc.widen_to_target = orig
    for a, b in zip(base["forecast"], raw["forecast"]):
        assert a["point"] == pytest.approx(b["point"])
        if b["lower"] > 0:  # lower bound is clipped at zero, so only compare unclipped rows
            assert (a["point"] - a["lower"]) == pytest.approx(f * (b["point"] - b["lower"]), rel=1e-9)
        assert (a["upper"] - a["point"]) == pytest.approx(f * (b["upper"] - b["point"]), rel=1e-9)


def test_unclean_holdout_is_never_widened_on_a_guess():
    short = generate_demand(n_weeks=30)
    for r in analyze_demand(short)["skus"]:
        if not r["backtest"]["clean_holdout"]:
            assert r["interval"]["widening_factor"] == 1.0 and r["interval"]["holdout_coverage"] is None
