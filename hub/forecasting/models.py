"""
Demand forecasting models, numpy only.

Every model has the same signature:

    fn(history, horizon, season_length) -> np.ndarray of length `horizon`

and uses only the values in `history`. Smoothing parameters are fitted on
that history by a coarse grid search that minimises one-step-ahead squared
error, vectorised over the grid so a fit stays fast.

Models (ordered simple to complex, which is also the tie-break order when
two models score the same in a backtest):

    naive            last value carried forward (the baseline)
    seasonal_naive   same period of the last season
    ses              simple exponential smoothing (flat forecast)
    holt             linear trend
    holt_damped      linear trend with damping (safer over long horizons)
    holt_winters     additive trend and additive seasonality

Limits, stated plainly: additive seasonality only, no external regressors
(promotions, price, holidays), no intermittent-demand method (Croston), and
the parameter grids are coarse. The backtest in `backtest.py` is what says
whether a model is worth using on a given series, not this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np


class InsufficientHistory(ValueError):
    """The history is too short for the requested model or backtest."""


def as_series(y) -> np.ndarray:
    arr = np.asarray(y, dtype=float)
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("series must be a non-empty 1-D array")
    if not np.all(np.isfinite(arr)):
        raise ValueError("series contains NaN or infinite values")
    return arr


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------
def naive(y, horizon: int, season_length: int = 1) -> np.ndarray:
    y = as_series(y)
    return np.full(horizon, y[-1])


def seasonal_naive(y, horizon: int, season_length: int) -> np.ndarray:
    y = as_series(y)
    m = int(season_length)
    if m < 2:
        raise InsufficientHistory("seasonal_naive needs season_length >= 2")
    if y.size < m:
        raise InsufficientHistory(f"seasonal_naive needs at least {m} observations")
    return y[-m:][np.arange(horizon) % m]


# --------------------------------------------------------------------------
# Exponential smoothing family
# --------------------------------------------------------------------------
_SES_ALPHAS = np.linspace(0.05, 1.0, 20)


def ses(y, horizon: int, season_length: int = 1) -> np.ndarray:
    y = as_series(y)
    if y.size < 3:
        raise InsufficientHistory("ses needs at least 3 observations")
    alpha = _SES_ALPHAS
    level = np.full(alpha.size, y[0])
    sse = np.zeros(alpha.size)
    for v in y[1:]:
        e = v - level
        sse += e * e
        level = level + alpha * e
    return np.full(horizon, level[int(np.argmin(sse))])


def _grid(*axes) -> tuple[np.ndarray, ...]:
    mesh = np.meshgrid(*axes, indexing="ij")
    return tuple(m.ravel() for m in mesh)


_HOLT_ALPHA, _HOLT_BETA = _grid([0.1, 0.3, 0.5, 0.8], [0.05, 0.2, 0.5])
_HOLT_PHI = np.ones_like(_HOLT_ALPHA)
_DAMP_ALPHA, _DAMP_BETA, _DAMP_PHI = _grid([0.1, 0.3, 0.5, 0.8], [0.05, 0.2, 0.5], [0.8, 0.9, 0.98])


def _holt_fit(y: np.ndarray, alpha: np.ndarray, beta: np.ndarray, phi: np.ndarray):
    k = min(3, y.size - 1)
    level = np.full(alpha.size, y[0])
    trend = np.full(alpha.size, (y[k] - y[0]) / k)
    sse = np.zeros(alpha.size)
    for v in y[1:]:
        pred = level + phi * trend
        e = v - pred
        sse += e * e
        level = pred + alpha * e
        trend = phi * trend + alpha * beta * e
    j = int(np.argmin(sse))
    return float(level[j]), float(trend[j]), float(phi[j])


def _trend_path(level: float, trend: float, phi: float, horizon: int) -> np.ndarray:
    steps = np.arange(1, horizon + 1)
    if phi == 1.0:
        return level + trend * steps
    return level + trend * np.cumsum(phi ** steps)


def holt(y, horizon: int, season_length: int = 1) -> np.ndarray:
    y = as_series(y)
    if y.size < 4:
        raise InsufficientHistory("holt needs at least 4 observations")
    level, trend, phi = _holt_fit(y, _HOLT_ALPHA, _HOLT_BETA, _HOLT_PHI)
    return _trend_path(level, trend, phi, horizon)


def holt_damped(y, horizon: int, season_length: int = 1) -> np.ndarray:
    y = as_series(y)
    if y.size < 4:
        raise InsufficientHistory("holt_damped needs at least 4 observations")
    level, trend, phi = _holt_fit(y, _DAMP_ALPHA, _DAMP_BETA, _DAMP_PHI)
    return _trend_path(level, trend, phi, horizon)


_HW_ALPHA, _HW_BETA, _HW_GAMMA = _grid([0.05, 0.1, 0.2, 0.4], [0.01, 0.05, 0.1], [0.05, 0.2, 0.5])


def holt_winters(y, horizon: int, season_length: int) -> np.ndarray:
    """Additive trend, additive seasonality, error-correction form."""
    y = as_series(y)
    m = int(season_length)
    if m < 2:
        raise InsufficientHistory("holt_winters needs season_length >= 2")
    if y.size < 2 * m:
        raise InsufficientHistory(f"holt_winters needs at least {2 * m} observations (two seasons)")
    n = y.size
    centre = (m - 1) / 2.0
    first, second = y[:m], y[m : 2 * m]
    trend0 = (second.mean() - first.mean()) / m
    level0 = first.mean()
    seas0 = first - (level0 + trend0 * (np.arange(m) - centre))

    alpha, beta, gamma = _HW_ALPHA, _HW_BETA, _HW_GAMMA
    g = alpha.size
    level = np.full(g, level0 + trend0 * (m - 1 - centre))
    trend = np.full(g, trend0)
    seas = np.tile(seas0, (g, 1))
    sse = np.zeros(g)
    for t in range(m, n):
        i = t % m
        pred = level + trend + seas[:, i]
        e = y[t] - pred
        sse += e * e
        level_new = level + trend + alpha * e
        trend = trend + alpha * beta * e
        seas[:, i] += gamma * (1.0 - alpha) * e
        level = level_new
    j = int(np.argmin(sse))
    steps = np.arange(1, horizon + 1)
    return level[j] + trend[j] * steps + seas[j, (n + steps - 1) % m]


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ModelSpec:
    name: str
    fn: Callable[..., np.ndarray]
    min_history: Callable[[int], int]  # season_length -> minimum observations
    seasonal: bool
    description: str


MODELS: dict[str, ModelSpec] = {
    s.name: s
    for s in (
        ModelSpec("naive", naive, lambda m: 1, False, "Last value carried forward"),
        ModelSpec("seasonal_naive", seasonal_naive, lambda m: max(m, 2), True, "Same period of the last season"),
        ModelSpec("ses", ses, lambda m: 3, False, "Simple exponential smoothing"),
        ModelSpec("holt", holt, lambda m: 4, False, "Linear trend exponential smoothing"),
        ModelSpec("holt_damped", holt_damped, lambda m: 4, False, "Damped trend exponential smoothing"),
        ModelSpec("holt_winters", holt_winters, lambda m: 2 * max(m, 2), True, "Additive trend and seasonality"),
    )
}
MODEL_ORDER = list(MODELS)


def applicable(name: str, n_obs: int, season_length: int) -> tuple[bool, str]:
    spec = MODELS[name]
    if spec.seasonal and season_length < 2:
        return False, "needs a seasonal period of at least 2"
    need = spec.min_history(season_length)
    if n_obs < need:
        return False, f"needs {need} observations, have {n_obs}"
    return True, ""


def forecast(name: str, y, horizon: int, season_length: int = 1, non_negative: bool = True) -> np.ndarray:
    """Run one registered model. Demand cannot be negative, so clip at zero by default."""
    if name not in MODELS:
        raise KeyError(f"unknown model '{name}', choose from {MODEL_ORDER}")
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    out = np.asarray(MODELS[name].fn(y, horizon, season_length), dtype=float)
    return np.maximum(out, 0.0) if non_negative else out
