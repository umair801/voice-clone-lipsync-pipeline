import math

import pytest

from hub.forecasting.inventory import (
    eoq,
    plan_inventory,
    reorder_point,
    safety_stock_classical,
    safety_stock_from_error,
    z_for_service_level,
)


def test_eoq_known_value():
    assert eoq(1000, 50, 2) == pytest.approx(math.sqrt(50000))


def test_eoq_rejects_bad_costs():
    with pytest.raises(ValueError):
        eoq(1000, 0, 2)
    with pytest.raises(ValueError):
        eoq(1000, 50, -1)


def test_z_values():
    assert z_for_service_level(0.95) == pytest.approx(1.6449, abs=1e-3)
    assert z_for_service_level(0.975) == pytest.approx(1.95996, abs=1e-4)
    with pytest.raises(ValueError):
        z_for_service_level(1.0)


def test_classical_safety_stock():
    assert safety_stock_classical(10, 4, 0.975) == pytest.approx(1.95996 * 20, abs=1e-3)
    with_lt_var = safety_stock_classical(10, 4, 0.975, lead_time_std_periods=1, mean_demand_per_period=50)
    assert with_lt_var == pytest.approx(1.95996 * math.sqrt(4 * 100 + 2500), abs=1e-3)


def test_safety_stock_from_error_and_rop():
    ss = safety_stock_from_error(9.0, 0.95)
    assert ss == pytest.approx(1.6449 * 9, abs=1e-2)
    assert reorder_point(300, ss) == pytest.approx(300 + ss)
    assert reorder_point(-5, 10) == 10


def _report(**over):
    base = {
        "sku": "X",
        "data_source": "user_data",
        "horizon": 4,
        "forecast": [{"point": 100.0}] * 4,
        "cumulative_error_std_by_lead": [5.0, 7.0, 9.0, 10.0],
        "beats_naive_baseline": True,
        "warnings": [],
    }
    base.update(over)
    return base


def test_plan_uses_error_over_the_lead_time():
    p = plan_inventory(_report(), 3, 0.95, on_hand=200, on_order=0, order_cost=50, holding_cost_per_unit_year=2)
    assert p["expected_lead_time_demand"] == 300
    assert p["lead_time_error_std"] == 9.0
    assert p["safety_stock"] == pytest.approx(1.6449 * 9, abs=1e-2)
    assert p["reorder_point"] == pytest.approx(300 + p["safety_stock"])
    assert p["order_now"]
    assert p["eoq"] == pytest.approx(math.sqrt(2 * 100 * 52 * 50 / 2))
    assert p["suggested_order_qty"] == pytest.approx(max(p["eoq"], p["reorder_point"] - 200))


def test_no_order_when_position_covers_reorder_point():
    p = plan_inventory(_report(), 3, 0.95, on_hand=300, on_order=100, order_cost=50, holding_cost_per_unit_year=2)
    assert not p["order_now"] and p["suggested_order_qty"] == 0.0


def test_lead_time_beyond_horizon_rejected():
    with pytest.raises(ValueError):
        plan_inventory(_report(), 5, 0.95, 0, 0, 50, 2)
    with pytest.raises(ValueError):
        plan_inventory(_report(), 0, 0.95, 0, 0, 50, 2)


def test_missing_backtest_error_is_flagged_not_hidden():
    p = plan_inventory(_report(cumulative_error_std_by_lead=None), 2, 0.95, 0, 0, 50, 2)
    assert p["safety_stock"] == 0.0
    assert p["safety_stock_method"] == "unavailable_no_backtest_errors"
    assert any("Do not use" in w for w in p["warnings"])


def test_unvalidated_forecast_is_warned():
    p = plan_inventory(_report(beats_naive_baseline=False), 2, 0.95, 0, 0, 50, 2)
    assert any("naive baseline" in w for w in p["warnings"])
