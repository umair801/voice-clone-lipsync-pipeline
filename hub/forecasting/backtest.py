"""
Rolling-origin backtest and forecast accuracy metrics.

For each origin t the model sees only y[:t] and forecasts y[t : t+horizon].
Nothing after t is ever passed to a model (tests assert this by changing the
future and checking the forecast does not move).

Metrics are computed on pooled absolute errors:

    WAPE = sum(|actual - forecast|) / sum(|actual|)
    bias = (sum(forecast) - sum(actual)) / sum(actual)   (positive = over-forecast)

WAPE is undefined when actuals sum to zero, in which case it is None rather
than a made-up number.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .models import MODEL_ORDER, InsufficientHistory, applicable, as_series, forecast


def wape(actual, predicted) -> float | None:
    a = np.asarray(actual, dtype=float)
    f = np.asarray(predicted, dtype=float)
    denom = float(np.abs(a).sum())
    if denom == 0.0:
        return None
    return float(np.abs(a - f).sum() / denom)


def bias(actual, predicted) -> float | None:
    a = np.asarray(actual, dtype=float)
    f = np.asarray(predicted, dtype=float)
    denom = float(np.abs(a).sum())
    if denom == 0.0:
        return None
    return float((f.sum() - a.sum()) / denom)


def mae(actual, predicted) -> float:
    a = np.asarray(actual, dtype=float)
    f = np.asarray(predicted, dtype=float)
    return float(np.abs(a - f).mean())


def default_min_train(n_obs: int, horizon: int, season_length: int, min_origins: int = 12) -> int:
    """Smallest training window that still leaves `min_origins` origins when possible."""
    wanted = 2 * season_length if season_length > 1 else 8
    latest_ok = n_obs - horizon - (min_origins - 1)
    min_train = wanted if wanted <= latest_ok else min(wanted, latest_ok)
    min_train = max(8, min_train)
    if min_train > n_obs - horizon:
        raise InsufficientHistory(
            f"{n_obs} observations are not enough for a backtest with horizon {horizon} (need at least {8 + horizon})"
        )
    return int(min_train)


@dataclass
class ForecastTable:
    """All out-of-sample forecasts from one rolling-origin run."""

    origins: np.ndarray  # shape (k,): index of first forecast period
    actuals: np.ndarray  # shape (k, H)
    forecasts: dict[str, np.ndarray] = field(default_factory=dict)  # model -> (k, H)
    skipped: dict[str, str] = field(default_factory=dict)  # model -> reason

    @property
    def n_origins(self) -> int:
        return int(self.origins.size)

    @property
    def horizon(self) -> int:
        return int(self.actuals.shape[1])

    def errors(self, model: str, idx=None) -> np.ndarray:
        """actual - forecast, shape (k, H)."""
        e = self.actuals - self.forecasts[model]
        return e if idx is None else e[idx]

    def score(self, model: str, idx=None) -> dict:
        a = self.actuals if idx is None else self.actuals[idx]
        f = self.forecasts[model] if idx is None else self.forecasts[model][idx]
        return {
            "wape": wape(a, f),
            "bias": bias(a, f),
            "mae": mae(a, f),
            "abs_error_sum": float(np.abs(a - f).sum()),
            "actual_sum": float(np.abs(a).sum()),
            "n_origins": int(a.shape[0]),
        }


def collect_forecasts(
    y,
    horizon: int,
    season_length: int = 1,
    min_train: int | None = None,
    step: int = 1,
    models: list[str] | None = None,
) -> ForecastTable:
    y = as_series(y)
    if horizon < 1 or step < 1:
        raise ValueError("horizon and step must be >= 1")
    n = y.size
    if min_train is None:
        min_train = default_min_train(n, horizon, season_length)
    if min_train < 2 or min_train + horizon > n:
        raise InsufficientHistory(f"min_train={min_train} with horizon={horizon} does not fit in {n} observations")

    origins = np.arange(min_train, n - horizon + 1, step)
    actuals = np.stack([y[o : o + horizon] for o in origins])

    table = ForecastTable(origins=origins, actuals=actuals)
    for name in models or MODEL_ORDER:
        ok, why = applicable(name, min_train, season_length)
        if not ok:
            table.skipped[name] = why
            continue
        table.forecasts[name] = np.stack([forecast(name, y[:o], horizon, season_length) for o in origins])
    if "naive" not in table.forecasts:
        raise InsufficientHistory("the naive baseline could not be evaluated")
    return table


def split_origins(k: int, horizon: int, step: int, selection_share: float = 0.6, min_holdout: int = 5):
    """
    Chronological split of origin indices into (selection, holdout).

    An embargo of ceil((horizon-1)/step) origins sits between them so that no
    target value used to pick the model is also used to judge it. When there
    are too few origins for a clean split, both sets are all origins and
    `clean` is False: the headline numbers are then optimistic and are flagged.
    """
    n_sel = int(np.ceil(selection_share * k))
    gap = int(np.ceil(max(horizon - 1, 0) / step))
    hold_start = n_sel + gap
    if k - hold_start >= min_holdout and n_sel >= 3:
        return np.arange(0, n_sel), np.arange(hold_start, k), True
    allk = np.arange(k)
    return allk, allk, False
