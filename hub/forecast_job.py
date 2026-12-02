"""
One forecasting job: load data, analyse demand, plan inventory, analyse
receivables. Pure function of its parameters, no HTTP and no globals, so the
supervisor and the tests call it the same way.

Parameters (dict):
    use_sample        true -> deterministic SYNTHETIC data, labelled as such
    demand_path / invoices_path / payables_path   CSV files (see loaders)
    horizon           forecast periods, default 8
    season_length     None = automatic (yearly only with enough history)
    inventory         {lead_time_periods, service_level, order_cost,
                       holding_cost_per_unit_year, stock: {sku: {on_hand, on_order}}}
                      Plans are produced only for SKUs listed in stock.
    opening_balance   cash at the start of the projection
    as_of             ISO date for the receivables view, default today
    weeks             cash projection length, default 8
"""
from __future__ import annotations

from datetime import date

from hub.forecasting import (
    DataValidationError,
    analyze_demand,
    finance_report,
    load_demand_csv,
    load_invoices_csv,
    load_payables_csv,
    plan_inventory,
)
from hub.forecasting.sample_data import (
    DEFAULT_AS_OF,
    generate_demand,
    generate_invoices,
    generate_payables,
)
from hub.forecasting.types import DATA_SOURCE_SYNTHETIC


class ForecastJobError(Exception):
    """Bad parameters or unusable input data. The message is safe to show the user."""


def _issues(result) -> list[dict]:
    return result.issues_dict()


def run_forecast_job(params: dict) -> dict:
    use_sample = bool(params.get("use_sample"))
    paths = {k: params.get(k) for k in ("demand_path", "invoices_path", "payables_path")}
    if not use_sample and not any(paths.values()):
        raise ForecastJobError("Provide at least one CSV file or set use_sample to true.")

    horizon = 8 if params.get("horizon") is None else int(params["horizon"])
    weeks = 8 if params.get("weeks") is None else int(params["weeks"])
    if not 1 <= horizon <= 26:
        raise ForecastJobError("horizon must be between 1 and 26 periods")
    if not 1 <= weeks <= 26:
        raise ForecastJobError("weeks must be between 1 and 26")

    sources: set[str] = set()
    input_issues: dict[str, list[dict]] = {}
    series, invoices, payables = None, None, None

    try:
        if use_sample:
            series, invoices, payables = generate_demand(), generate_invoices(), generate_payables()
            sources.add(DATA_SOURCE_SYNTHETIC)
            as_of = DEFAULT_AS_OF
            opening = 60000.0 if params.get("opening_balance") is None else float(params["opening_balance"])
        else:
            if paths["demand_path"]:
                r = load_demand_csv(paths["demand_path"])
                series, input_issues["demand"] = r.data, _issues(r)
                sources.add(r.data_source)
            if paths["invoices_path"]:
                r = load_invoices_csv(paths["invoices_path"])
                invoices, input_issues["invoices"] = r.data, _issues(r)
                sources.add(r.data_source)
            if paths["payables_path"]:
                r = load_payables_csv(paths["payables_path"])
                payables, input_issues["payables"] = r.data, _issues(r)
                sources.add(r.data_source)
            raw_as_of = params.get("as_of")
            try:
                as_of = date.fromisoformat(raw_as_of) if raw_as_of else date.today()
            except ValueError as exc:
                raise ForecastJobError(f"as_of '{raw_as_of}' is not an ISO date") from exc
            opening = float(params.get("opening_balance") or 0.0)
    except DataValidationError as exc:
        raise ForecastJobError(str(exc)) from exc

    synthetic = DATA_SOURCE_SYNTHETIC in sources
    data_source = DATA_SOURCE_SYNTHETIC if synthetic else "user_data"

    result: dict = {
        "data_source": data_source, "synthetic": synthetic, "as_of": as_of.isoformat(),
        "horizon": horizon, "input_issues": input_issues,
        "demand": None, "inventory": None, "finance": None,
    }

    if series:
        result["demand"] = analyze_demand(series, horizon=horizon, season_length=params.get("season_length"))
        inv = params.get("inventory")
        if inv:
            result["inventory"] = _plan(result["demand"], inv)
    elif params.get("inventory"):
        raise ForecastJobError("Inventory planning needs a demand file.")

    if invoices:
        result["finance"] = finance_report(
            invoices, payables or [], opening, as_of, weeks=weeks,
            data_source=DATA_SOURCE_SYNTHETIC if synthetic else "user_data",
        )
    elif payables and not invoices:
        raise ForecastJobError("A payables file needs an invoices file to project cash against.")
    return result


def _plan(demand: dict, inv: dict) -> dict:
    required = ("lead_time_periods", "service_level", "order_cost", "holding_cost_per_unit_year")
    missing = [k for k in required if inv.get(k) is None]
    if missing:
        raise ForecastJobError(f"inventory is missing: {', '.join(missing)}")
    stock = inv.get("stock") or {}
    plans, errors = [], []
    for report in demand["skus"]:
        s = stock.get(report["sku"])
        if s is None:
            continue
        try:
            plans.append(
                plan_inventory(
                    report, inv["lead_time_periods"], float(inv["service_level"]),
                    float(s.get("on_hand", 0)), float(s.get("on_order", 0)),
                    float(inv["order_cost"]), float(inv["holding_cost_per_unit_year"]),
                )
            )
        except ValueError as exc:
            errors.append({"sku": report["sku"], "error": str(exc)})
    not_planned = [r["sku"] for r in demand["skus"] if r["sku"] not in stock]
    return {"plans": plans, "errors": errors, "skus_without_stock_entry": not_planned}
