import numpy as np
import pytest

from hub.forecasting.models import (
    InsufficientHistory,
    applicable,
    forecast,
    holt,
    holt_damped,
    holt_winters,
    naive,
    seasonal_naive,
    ses,
)


def test_naive_repeats_last_value():
    assert naive([1, 2, 5], 3).tolist() == [5, 5, 5]


def test_seasonal_naive_repeats_last_season():
    y = [1, 2, 3, 4, 1, 2, 3, 4, 1, 2]
    assert seasonal_naive(y, 6, 4).tolist() == [3, 4, 1, 2, 3, 4]


def test_seasonal_naive_needs_a_season():
    with pytest.raises(InsufficientHistory):
        seasonal_naive([1, 2, 3], 2, 4)
    with pytest.raises(InsufficientHistory):
        seasonal_naive([1, 2, 3], 2, 1)


def test_ses_constant_series_is_constant():
    assert np.allclose(ses([7.0] * 20, 4), 7.0)


def test_holt_recovers_a_noiseless_linear_trend():
    y = 10 + 2 * np.arange(30)
    out = holt(y, 5)
    assert np.allclose(out, 10 + 2 * np.arange(30, 35))


def test_damped_trend_grows_slower_than_undamped():
    y = 10 + 2 * np.arange(30)
    d = holt_damped(y, 8)
    u = holt(y, 8)
    assert d[-1] - d[0] < u[-1] - u[0]


def test_holt_winters_exact_on_noiseless_seasonal_trend():
    m, n = 12, 60
    t = np.arange(n + 12)
    full = 100 + 1.5 * t + 20 * np.sin(2 * np.pi * t / m)
    out = holt_winters(full[:n], 12, m)
    assert np.allclose(out, full[n:], atol=1e-6)


def test_holt_winters_needs_two_seasons():
    with pytest.raises(InsufficientHistory):
        holt_winters(np.arange(20.0), 4, 12)
    with pytest.raises(InsufficientHistory):
        holt_winters(np.arange(40.0), 4, 1)


def test_applicable_gives_reasons():
    ok, why = applicable("holt_winters", 20, 12)
    assert not ok and "24" in why
    ok, why = applicable("seasonal_naive", 50, 1)
    assert not ok and "seasonal" in why
    assert applicable("naive", 1, 1) == (True, "")


def test_forecast_clips_negatives_by_default():
    y = np.linspace(20, 1, 20)  # falling fast
    assert holt(y, 10).min() < 0
    assert forecast("holt", y, 10).min() >= 0
    assert forecast("holt", y, 10, non_negative=False).min() < 0


def test_forecast_rejects_bad_input():
    with pytest.raises(ValueError):
        forecast("naive", [1.0, float("nan")], 2)
    with pytest.raises(KeyError):
        forecast("arima", [1.0, 2.0], 2)
    with pytest.raises(ValueError):
        forecast("naive", [1.0], 0)
