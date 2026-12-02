"""run_forecast_job: parameters, labelling, validation, inventory wiring."""
import pytest

from hub.forecast_job import ForecastJobError, run_forecast_job
from hub.forecasting.sample_data import write_sample_csvs

INV = {"lead_time_periods": 2, "service_level": 0.95, "order_cost": 50, "holding_cost_per_unit_year": 4}


@pytest.fixture(scope="module")
def sample_result():
    return run_forecast_job({"use_sample": True})


def test_requires_some_input():
    with pytest.raises(ForecastJobError, match="at least one"):
        run_forecast_job({})


@pytest.mark.parametrize("key,val", [("horizon", 0), ("horizon", 27), ("weeks", 0), ("weeks", 30)])
def test_bounds_are_enforced(key, val):
    with pytest.raises(ForecastJobError):
        run_forecast_job({"use_sample": True, key: val})


def test_sample_run_is_labelled_synthetic_everywhere(sample_result):
    r = sample_result
    assert r["synthetic"] is True and r["data_source"] == "synthetic"
    assert r["as_of"] == "2026-06-30" and r["horizon"] == 8
    assert r["demand"] and r["finance"] and r["inventory"] is None
    assert r["finance"]["data_source"] == "synthetic"


def test_sample_run_is_deterministic(sample_result):
    again = run_forecast_job({"use_sample": True})
    assert again["demand"]["portfolio"] == sample_result["demand"]["portfolio"]
    assert again["finance"]["dso_90d"] == sample_result["finance"]["dso_90d"]


def test_inventory_plans_only_for_skus_with_stock(sample_result):
    r = run_forecast_job({"use_sample": True, "inventory": {**INV, "stock": {"SKU-STABLE": {"on_hand": 100, "on_order": 0}}}})
    inv = r["inventory"]
    assert [p["sku"] for p in inv["plans"]] == ["SKU-STABLE"]
    assert "SKU-STABLE" not in inv["skus_without_stock_entry"]
    assert len(inv["skus_without_stock_entry"]) == len(r["demand"]["skus"]) - 1


def test_inventory_missing_fields_is_a_clear_error():
    bad = {"lead_time_periods": 2, "stock": {"SKU-STABLE": {"on_hand": 1}}}
    with pytest.raises(ForecastJobError, match="service_level"):
        run_forecast_job({"use_sample": True, "inventory": bad})


def test_user_csvs_are_not_labelled_synthetic(tmp_path):
    paths = write_sample_csvs(tmp_path)
    # strip the SYNTHETIC marker so this behaves like a client's own file
    for p in tmp_path.glob("*.csv"):
        lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#")]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    demand = str(next(tmp_path.glob("*demand*.csv")))
    invoices = str(next(tmp_path.glob("*invoice*.csv")))
    r = run_forecast_job({"demand_path": demand, "invoices_path": invoices, "as_of": "2026-06-30", "opening_balance": 1000})
    assert r["synthetic"] is False and r["data_source"] == "user_data"
    assert r["as_of"] == "2026-06-30" and r["finance"] is not None


def test_one_synthetic_input_makes_the_whole_run_synthetic(tmp_path):
    write_sample_csvs(tmp_path)  # files keep their SYNTHETIC marker
    demand = str(next(tmp_path.glob("*demand*.csv")))
    r = run_forecast_job({"demand_path": demand, "as_of": "2026-06-30"})
    assert r["synthetic"] is True


def test_bad_as_of_and_bad_files_give_user_safe_errors(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("sku,period,units\nA,not-a-date,5\n", encoding="utf-8")
    with pytest.raises(ForecastJobError):
        run_forecast_job({"demand_path": str(f)})
    ok = tmp_path / "ok.csv"
    write_sample_csvs(tmp_path)
    inv = str(next(tmp_path.glob("*invoice*.csv")))
    with pytest.raises(ForecastJobError, match="ISO date"):
        run_forecast_job({"invoices_path": inv, "as_of": "tomorrow"})


def test_inventory_without_demand_and_payables_without_invoices(tmp_path):
    write_sample_csvs(tmp_path)
    inv = str(next(tmp_path.glob("*invoice*.csv")))
    pay = str(next(tmp_path.glob("*payable*.csv")))
    with pytest.raises(ForecastJobError, match="demand file"):
        run_forecast_job({"invoices_path": inv, "inventory": {**INV, "stock": {}}, "as_of": "2026-06-30"})
    with pytest.raises(ForecastJobError, match="invoices file"):
        run_forecast_job({"payables_path": pay, "as_of": "2026-06-30"})
