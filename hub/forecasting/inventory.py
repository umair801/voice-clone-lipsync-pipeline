"""
Inventory planning: safety stock, reorder point, EOQ.

Safety stock is sized from forecast error, not from raw demand variance.
Using the standard deviation of the cumulative forecast error over the lead
time (taken from the backtest) captures both demand noise and model error
over exactly the window that matters. When no backtest error is available,
the classical formula z * sigma_d * sqrt(L) is used and labelled as such.

Assumptions: normally distributed lead-time forecast error, a fixed or
independently varying lead time, a single review policy (continuous review,
order when the inventory position falls to the reorder point), and no
quantity discounts or capacity limits.
"""
from __future__ import annotations

import math
from statistics import NormalDist


def z_for_service_level(service_level: float) -> float:
    if not 0.5 < service_level < 1.0:
        raise ValueError("service_level must be between 0.5 and 1 (exclusive)")
    return NormalDist().inv_cdf(service_level)


def safety_stock_from_error(lead_time_error_std: float, service_level: float) -> float:
    if lead_time_error_std < 0:
        raise ValueError("lead_time_error_std must be >= 0")
    return z_for_service_level(service_level) * lead_time_error_std


def safety_stock_classical(
    demand_std_per_period: float,
    lead_time_periods: float,
    service_level: float,
    lead_time_std_periods: float = 0.0,
    mean_demand_per_period: float = 0.0,
) -> float:
    """z * sqrt(L * sigma_d^2 + mu_d^2 * sigma_L^2)."""
    if demand_std_per_period < 0 or lead_time_periods <= 0 or lead_time_std_periods < 0:
        raise ValueError("standard deviations must be >= 0 and lead time must be > 0")
    var = lead_time_periods * demand_std_per_period**2 + (mean_demand_per_period * lead_time_std_periods) ** 2
    return z_for_service_level(service_level) * math.sqrt(var)


def reorder_point(expected_lead_time_demand: float, safety_stock: float) -> float:
    return max(expected_lead_time_demand, 0.0) + max(safety_stock, 0.0)


def eoq(annual_demand: float, order_cost: float, holding_cost_per_unit_year: float) -> float:
    """Economic order quantity: sqrt(2 D S / H)."""
    if annual_demand < 0:
        raise ValueError("annual_demand must be >= 0")
    if order_cost <= 0 or holding_cost_per_unit_year <= 0:
        raise ValueError("order_cost and holding_cost_per_unit_year must be > 0")
    return math.sqrt(2.0 * annual_demand * order_cost / holding_cost_per_unit_year)


def plan_inventory(
    sku_report: dict,
    lead_time_periods: int,
    service_level: float,
    on_hand: float,
    on_order: float,
    order_cost: float,
    holding_cost_per_unit_year: float,
    periods_per_year: float = 52.0,
) -> dict:
    """
    Turn one analyze_series report into an ordering recommendation.

    `lead_time_periods` is rounded up to whole forecast periods and must not
    exceed the report's horizon.
    """
    horizon = sku_report["horizon"]
    lead = int(math.ceil(lead_time_periods))
    if lead < 1 or lead > horizon:
        raise ValueError(f"lead_time_periods must be between 1 and the forecast horizon ({horizon})")

    points = [r["point"] for r in sku_report["forecast"]]
    lead_demand = float(sum(points[:lead]))
    mean_per_period = float(sum(points) / len(points))

    cum_std = sku_report.get("cumulative_error_std_by_lead")
    method = "forecast_error_over_lead_time"
    if cum_std:
        sigma_lt = float(cum_std[lead - 1])
    else:
        method = "unavailable_no_backtest_errors"
        sigma_lt = 0.0

    ss = safety_stock_from_error(sigma_lt, service_level)
    rop = reorder_point(lead_demand, ss)
    position = on_hand + on_order
    order_qty_eoq = eoq(mean_per_period * periods_per_year, order_cost, holding_cost_per_unit_year)
    order_now = position <= rop
    suggested = max(order_qty_eoq, rop - position) if order_now else 0.0

    warnings = list(sku_report.get("warnings", []))
    if method != "forecast_error_over_lead_time":
        warnings.append("No backtest error available, so safety stock is 0. Do not use this plan as is.")
    if not sku_report.get("beats_naive_baseline"):
        warnings.append("The forecast did not beat the naive baseline on held-out data; treat the plan as indicative.")

    return {
        "sku": sku_report["sku"],
        "data_source": sku_report["data_source"],
        "lead_time_periods": lead,
        "service_level": service_level,
        "z": z_for_service_level(service_level),
        "expected_lead_time_demand": lead_demand,
        "lead_time_error_std": sigma_lt,
        "safety_stock_method": method,
        "safety_stock": ss,
        "reorder_point": rop,
        "inventory_position": position,
        "order_now": bool(order_now),
        "eoq": order_qty_eoq,
        "suggested_order_qty": float(suggested),
        "warnings": warnings,
    }
