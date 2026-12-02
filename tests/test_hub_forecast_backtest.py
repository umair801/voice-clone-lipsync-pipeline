import numpy as np
import pytest

from hub.forecasting.backtest import (
    bias,
    collect_forecasts,
    default_min_train,
    split_origins,
    wape,
)
from hub.forecasting.models import InsufficientHistory


def test_wape_and_bias_by_hand():
    assert wape([10, 20], [12, 17]) == pytest.approx(5 / 30)
    assert bias([10, 20], [12, 17]) == pytest.approx(-1 / 30)


def test_wape_undefined_for_zero_actuals():
    assert wape([0, 0], [1, 2]) is None
    assert bias([0, 0], [1, 2]) is None


def test_collect_forecasts_shapes_and_origin_count():
    y = np.arange(40.0)
    t = collect_forecasts(y, horizon=4, season_length=1, min_train=20)
    assert t.origins.tolist() == list(range(20, 37))
    assert t.actuals.shape == (17, 4)
    assert t.forecasts["naive"].shape == (17, 4)
    assert t.actuals[0].tolist() == [20, 21, 22, 23]
    assert "seasonal_naive" in t.skipped  # season_length 1 is not seasonal


def test_no_look_ahead_future_values_do_not_change_past_forecasts():
    rng = np.random.default_rng(1)
    y1 = 100 + rng.normal(0, 5, 60)
    y2 = y1.copy()
    y2[40:] += 500  # change everything from index 40 on
    t1 = collect_forecasts(y1, 4, 1, min_train=20)
    t2 = collect_forecasts(y2, 4, 1, min_train=20)
    usable = t1.origins <= 40  # an origin at or before 40 sees only y[:origin]
    assert usable.sum() > 5
    for name in t1.forecasts:
        assert np.allclose(t1.forecasts[name][usable], t2.forecasts[name][usable]), name
    # while forecasts made after the change do move
    assert not np.allclose(t1.forecasts["naive"][~usable], t2.forecasts["naive"][~usable])


def test_seasonal_models_skipped_with_reason_when_history_short():
    y = np.arange(30.0)
    t = collect_forecasts(y, 4, 12, min_train=14)
    assert "holt_winters" in t.skipped
    assert "seasonal_naive" in t.forecasts


def test_too_short_for_backtest_raises():
    with pytest.raises(InsufficientHistory):
        collect_forecasts(np.arange(10.0), 8, 1)
    with pytest.raises(InsufficientHistory):
        default_min_train(12, 8, 1)


def test_split_has_an_embargo_so_selection_never_sees_holdout_targets():
    k, horizon, step = 45, 8, 1
    sel, hold, clean = split_origins(k, horizon, step)
    assert clean
    origins = np.arange(52, 52 + k)
    last_selection_target = origins[sel[-1]] + horizon - 1
    assert last_selection_target < origins[hold[0]]
    assert len(set(sel) & set(hold)) == 0


def test_split_falls_back_and_says_so_when_too_few_origins():
    sel, hold, clean = split_origins(10, 8, 1)
    assert not clean
    assert sel.tolist() == hold.tolist() == list(range(10))
