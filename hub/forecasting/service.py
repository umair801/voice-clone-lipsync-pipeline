"""
Forecast reports: model selection, honest accuracy claims, intervals.

Procedure for one series
------------------------
1. Rolling-origin backtest of every applicable model (no look-ahead).
2. Split origins chronologically into a selection set and a held-out set,
   with an embargo between them. The model is picked on the selection set
   only. Headline accuracy is measured on the held-out set only, against the
   naive baseline on the same origins.
3. Prediction intervals are calibrated on the selection-set errors and their
   coverage is then measured on the held-out set. The intervals shipped with
   the forecast are recalibrated on all backtest errors. If the measured
   held-out coverage is clearly below target, the shipped intervals are
   widened by the smallest factor that reaches the target on those held-out
   origins. Both numbers are reported: the raw coverage, and the coverage
   after widening, which is labelled as tuned on the same origins and is
   therefore not an independent check.
4. The model is refitted on the full history and forecasts the horizon.

When there are too few origins for a clean split, the report says so and the
accuracy numbers are marked as indicative, never as validated.
"""
from __future__ import annotations

from datetime import timedelta
from statistics import NormalDist

import numpy as np

from .backtest import ForecastTable, collect_forecasts, split_origins
from .models import MODEL_ORDER, InsufficientHistory, forecast
from .types import DATA_SOURCE_SYNTHETIC, DemandSeries

INTERVAL_LEVEL = 0.8
COVERAGE_TOLERANCE = 0.05  # widen only when coverage is below target by more than this
WIDEN_STEP = 0.05
WIDEN_MAX = 3.0
MIN_IMPROVEMENT_PCT = 5.0
INTERMITTENT_ZERO_SHARE = 0.3
YEARLY_SEASON_WEEKS = 52


def _num(x):
    return None if x is None else float(x)


def calibrate_intervals(errors: np.ndarray, level: float = INTERVAL_LEVEL) -> list[dict | None]:
    """
    Error offsets per horizon step from backtest errors (actual - forecast).

    k >= 10 origins: empirical quantiles. 3 <= k < 10: normal approximation
    from the one-step error scaled by sqrt(h) (conservative random-walk
    scaling). k < 3: no interval.
    """
    k, horizon = errors.shape
    alpha = 1.0 - level
    z = NormalDist().inv_cdf(1.0 - alpha / 2.0)
    sigma1 = float(np.std(errors[:, 0], ddof=1)) if k >= 3 else None
    out: list[dict | None] = []
    for h in range(horizon):
        if k >= 10:
            lo, hi = np.quantile(errors[:, h], [alpha / 2.0, 1.0 - alpha / 2.0])
            out.append({"lower": float(lo), "upper": float(hi), "method": "empirical_quantile"})
        elif sigma1 is not None:
            s = sigma1 * float(np.sqrt(h + 1))
            out.append({"lower": -z * s, "upper": z * s, "method": "normal_scaled"})
        else:
            out.append(None)
    return out


def _scale_offsets(offsets: list[dict | None], factor: float) -> list[dict | None]:
    if factor == 1.0:
        return offsets
    return [None if o is None else {**o, "lower": o["lower"] * factor, "upper": o["upper"] * factor} for o in offsets]


def widen_to_target(
    errors: np.ndarray, offsets: list[dict | None], level: float, tolerance: float = COVERAGE_TOLERANCE
) -> tuple[float, float | None, float | None]:
    """
    Smallest factor (grid step WIDEN_STEP, cap WIDEN_MAX) that lifts the
    coverage of `offsets` on `errors` to `level`.

    Returns (factor, coverage_before, coverage_after). Factor is 1.0 when the
    coverage is unknown or within `tolerance` of the target. If even the cap
    cannot reach the target, the cap is returned and coverage_after shows by
    how much it still falls short.
    """
    before = _coverage(errors, offsets)
    if before is None or before >= level - tolerance:
        return 1.0, before, before
    factor, after = 1.0, before
    for factor in np.arange(1.0 + WIDEN_STEP, WIDEN_MAX + 1e-9, WIDEN_STEP):
        factor = float(round(factor, 4))
        after = _coverage(errors, _scale_offsets(offsets, factor))
        if after is not None and after >= level:
            break
    return factor, before, after


def _coverage(errors: np.ndarray, offsets: list[dict | None]) -> float | None:
    if any(o is None for o in offsets):
        return None
    lo = np.array([o["lower"] for o in offsets])
    hi = np.array([o["upper"] for o in offsets])
    return float(((errors >= lo) & (errors <= hi)).mean())


def _select(table: ForecastTable, sel_idx) -> str:
    scored = []
    for name in table.forecasts:
        w = table.score(name, sel_idx)["wape"]
        if w is not None:
            scored.append((w, MODEL_ORDER.index(name), name))
    return min(scored)[2] if scored else "naive"


def _auto_season_length(n: int, period_days: int, horizon: int) -> tuple[int, str | None]:
    if period_days != 7:
        return 1, None
    if n >= 2 * YEARLY_SEASON_WEEKS + horizon + 11:
        return YEARLY_SEASON_WEEKS, None
    return 1, (
        f"Only {n} weeks of history: yearly seasonality (52 weeks) was not evaluated. "
        "Two full years plus a backtest window are needed to test it."
    )


def analyze_series(
    series: DemandSeries,
    horizon: int = 8,
    season_length: int | None = None,
    step: int = 1,
    interval_level: float = INTERVAL_LEVEL,
    min_improvement_pct: float = MIN_IMPROVEMENT_PCT,
) -> dict:
    y = np.asarray(series.units, dtype=float)
    n = y.size
    warnings: list[str] = []

    if season_length is None:
        season_length, why = _auto_season_length(n, series.period_days, horizon)
        if why:
            warnings.append(why)

    zero_share = float((y == 0).mean())
    intermittent = zero_share > INTERMITTENT_ZERO_SHARE
    if intermittent:
        warnings.append(
            f"{zero_share:.0%} of periods have zero demand. This is intermittent demand: WAPE and the "
            "intervals are unreliable here and no intermittent-demand method (for example Croston) is implemented."
        )

    table = collect_forecasts(y, horizon, season_length, step=step)
    k = table.n_origins
    sel_idx, hold_idx, clean = split_origins(k, horizon, step)
    if not clean:
        warnings.append(
            f"Only {k} backtest origins: not enough for a separate held-out test. The accuracy figures below "
            "are indicative only (the same origins chose the model and scored it)."
        )

    chosen = _select(table, sel_idx)
    model_rows = {
        name: {
            "selection_wape": table.score(name, sel_idx)["wape"],
            "holdout_wape": table.score(name, hold_idx)["wape"],
            "holdout_bias": table.score(name, hold_idx)["bias"],
        }
        for name in table.forecasts
    }
    chosen_hold = table.score(chosen, hold_idx)
    naive_hold = table.score("naive", hold_idx)
    snaive_hold = table.score("seasonal_naive", hold_idx) if "seasonal_naive" in table.forecasts else None

    improvement = None
    if chosen_hold["wape"] is not None and naive_hold["wape"]:
        improvement = (naive_hold["wape"] - chosen_hold["wape"]) / naive_hold["wape"] * 100.0
    useless = chosen_hold["wape"] is not None and chosen_hold["wape"] >= 1.0
    beats = bool(
        clean
        and not intermittent
        and not useless
        and improvement is not None
        and improvement >= min_improvement_pct
    )

    if chosen_hold["wape"] is None:
        claim = "No demand in the held-out window, so accuracy cannot be measured."
    elif intermittent or useless:
        claim = (
            f"Intermittent or very noisy demand (held-out WAPE {chosen_hold['wape']:.2f}). No accuracy claim is made; "
            "a WAPE near or above 1 is no better than forecasting zero."
        )
    elif chosen == "naive":
        claim = "No candidate model beat the naive baseline on the selection window; the naive forecast is used."
    elif beats:
        claim = (
            f"{chosen} cut WAPE by {improvement:.1f}% versus the naive baseline on a held-out backtest "
            f"of {hold_idx.size} origins (WAPE {chosen_hold['wape']:.3f} vs {naive_hold['wape']:.3f})."
        )
    elif not clean:
        claim = f"{chosen} was selected, but the backtest is too short to validate it against the naive baseline."
    else:
        claim = (
            f"{chosen} did not beat the naive baseline by the required {min_improvement_pct:.0f}% on held-out "
            f"origins (WAPE {chosen_hold['wape']:.3f} vs {naive_hold['wape']:.3f}). Treat it as no better than naive."
        )

    # Interval honesty check: calibrate on selection errors, score on held-out errors.
    sel_offsets = calibrate_intervals(table.errors(chosen, sel_idx), interval_level)
    coverage = _coverage(table.errors(chosen, hold_idx), sel_offsets) if clean else None

    widen, coverage_after = 1.0, coverage
    if clean:
        widen, _, coverage_after = widen_to_target(table.errors(chosen, hold_idx), sel_offsets, interval_level)
    if widen > 1.0:
        reached = coverage_after is not None and coverage_after >= interval_level
        warnings.append(
            f"The {interval_level:.0%} intervals covered only {coverage:.0%} of held-out actuals, so the shipped "
            f"intervals were widened by a factor of {widen:.2f}. That factor was tuned on the same held-out origins: "
            f"coverage after widening is {coverage_after:.0%} on them and is not an independent check."
            + ("" if reached else f" Even the maximum widening ({WIDEN_MAX:.1f}x) did not reach the target.")
        )

    # Shipped intervals use every backtest error for the chosen model.
    all_err = table.errors(chosen)
    offsets = _scale_offsets(calibrate_intervals(all_err, interval_level), widen)
    point = forecast(chosen, y, horizon, season_length)
    rows = []
    for h in range(horizon):
        off = offsets[h]
        rows.append(
            {
                "period_start": (series.start + timedelta(days=series.period_days * (n + h))).isoformat(),
                "point": float(point[h]),
                "lower": None if off is None else float(max(point[h] + off["lower"], 0.0)),
                "upper": None if off is None else float(point[h] + off["upper"]),
            }
        )

    err_std = None
    cum_std = None
    if k >= 3:
        err_std = [float(s) for s in np.std(all_err, axis=0, ddof=1)]
        cum_std = [float(s) for s in np.std(np.cumsum(all_err, axis=1), axis=0, ddof=1)]

    return {
        "sku": series.sku,
        "data_source": series.data_source,
        "n_periods": int(n),
        "period_days": series.period_days,
        "last_period_start": series.period_start(n - 1).isoformat(),
        "season_length": int(season_length),
        "horizon": int(horizon),
        "backtest": {
            "n_origins": k,
            "min_train": int(table.origins[0]),
            "step": int(step),
            "selection_origins": int(sel_idx.size),
            "holdout_origins": int(hold_idx.size),
            "clean_holdout": bool(clean),
            "skipped_models": dict(table.skipped),
        },
        "models": model_rows,
        "selected_model": chosen,
        "baseline_naive": {k_: naive_hold[k_] for k_ in ("wape", "bias", "mae")},
        "baseline_seasonal_naive": None if snaive_hold is None else {k_: snaive_hold[k_] for k_ in ("wape", "bias", "mae")},
        "selected_holdout": {k_: chosen_hold[k_] for k_ in ("wape", "bias", "mae")},
        "improvement_vs_naive_pct": _num(improvement),
        "beats_naive_baseline": beats,
        "claim": claim,
        "forecast": rows,
        "interval": {
            "level": interval_level,
            "methods": sorted({o["method"] for o in offsets if o}),
            "calibration_origins": k,
            "holdout_coverage": _num(coverage),
            "widening_factor": float(widen),
            "holdout_coverage_after_widening": _num(coverage_after),
            "widening_basis": (
                "factor tuned on the held-out origins; coverage after widening is not an independent check"
                if widen > 1.0 else None
            ),
        },
        "error_std_by_horizon": err_std,
        "cumulative_error_std_by_lead": cum_std,
        "holdout_abs_error_sum": chosen_hold["abs_error_sum"],
        "holdout_actual_sum": chosen_hold["actual_sum"],
        "naive_holdout_abs_error_sum": naive_hold["abs_error_sum"],
        "warnings": warnings,
    }


def analyze_demand(
    series_list: list[DemandSeries],
    horizon: int = 8,
    season_length: int | None = None,
    step: int = 1,
    interval_level: float = INTERVAL_LEVEL,
) -> dict:
    """Analyse many SKUs. A SKU that cannot be backtested is reported, not dropped silently."""
    reports: list[dict] = []
    failed: list[dict] = []
    for s in series_list:
        try:
            reports.append(analyze_series(s, horizon, season_length, step, interval_level))
        except InsufficientHistory as exc:
            failed.append({"sku": s.sku, "reason": str(exc)})

    sources = {s.data_source for s in series_list}
    data_source = sources.pop() if len(sources) == 1 else "mixed"

    valid = [r for r in reports if r["backtest"]["clean_holdout"] and r["holdout_actual_sum"] > 0]
    portfolio: dict = {
        "n_skus": len(series_list),
        "n_analysed": len(reports),
        "n_failed": len(failed),
        "n_validated": len(valid),
        "n_beating_naive": sum(1 for r in reports if r["beats_naive_baseline"]),
        "pooled_wape_selected": None,
        "pooled_wape_naive": None,
        "pooled_improvement_pct": None,
    }
    if valid:
        actual = sum(r["holdout_actual_sum"] for r in valid)
        sel = sum(r["holdout_abs_error_sum"] for r in valid) / actual
        nai = sum(r["naive_holdout_abs_error_sum"] for r in valid) / actual
        portfolio["pooled_wape_selected"] = float(sel)
        portfolio["pooled_wape_naive"] = float(nai)
        portfolio["pooled_improvement_pct"] = float((nai - sel) / nai * 100.0) if nai > 0 else None

    caveats = [
        "Accuracy is measured on held-out historical windows. It does not guarantee future accuracy.",
        "No promotions, pricing, holidays or stock-outs are modelled; stock-outs in history understate true demand.",
        "Only the final forecast is refitted on all data; the reported accuracy comes from the backtest.",
    ]
    if data_source == DATA_SOURCE_SYNTHETIC:
        caveats.insert(
            0,
            "SYNTHETIC DATA: these figures show that the method works on generated series with known structure. "
            "They are not evidence of accuracy on real demand.",
        )
    return {"data_source": data_source, "portfolio": portfolio, "skus": reports, "failed": failed, "caveats": caveats}
