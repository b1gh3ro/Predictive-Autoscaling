"""The forecaster: features, the target, scoring, and the two routes that must agree."""

import numpy as np
import pytest

from pas import forecast
from pas.config import load_config
from pas.interfaces import Observation
from pas.sim.engine import demand_series
from pas.trace import Workload
from pas.util import PasError


@pytest.fixture
def workload():
    rng = np.random.default_rng(0)
    t = np.sort(rng.uniform(0, 3000, 900))
    return Workload(t, rng.integers(1, 2000, 900), rng.integers(1, 400, 900), 3600.0)


def test_grid_counts_arrivals_and_ideal_completions(cfg, workload):
    g = forecast.offline_grid(workload, cfg)
    assert g["requests"][-1] == 900 and g["completed"][-1] == 900
    assert g["prompt_tokens"][-1] == workload.input_tokens.sum()
    assert g["generation_tokens"][-1] == workload.output_tokens.sum()
    assert (g["in_system"] >= 0).all() and g["in_system"][-1] == 0


def test_peak_ahead_looks_only_forward(cfg):
    demand = np.zeros(300)
    demand[100] = 7
    y = forecast.peak_ahead(demand, cfg)                 # horizon 60 s, one value per 5 s
    assert y[9] == 7 and y[20] == 7                      # from t = 45, second 100 is within the next 60 s
    assert y[8] == 0 and y[21] == 0                      # at t = 40 it is still out of sight; at 105 it is past


@pytest.mark.parametrize("variant", list(forecast.VARIANTS))
def test_the_running_controller_computes_the_training_features(cfg, workload, variant, monkeypatch):
    """Feed the offline history to a Forecaster one scrape at a time: every row it builds must
    equal the row `features` computes for training."""
    g = forecast.offline_grid(workload, cfg)
    expected = forecast.features(g, np.arange(len(g["requests"])), cfg, variant)
    seen = []

    class Spy:
        def predict_one(self, row):
            seen.append(row)
            return 0.0

    f = forecast.Forecaster.__new__(forecast.Forecaster)
    monkeypatch.setattr(forecast, "FastTrees", lambda model: Spy())
    f.__init__(cfg, variant, None)
    for k in range(len(g["requests"])):
        counters = {key: int(g[key][k]) for key in forecast.COUNTERS}
        prediction = f.observe_and_predict(Observation(k * 5.0, (), extra={
            "scrape_s": k * 5.0, "counters": counters, "in_system": int(g["in_system"][k])}))
        assert prediction == g["in_system"][k]           # ratio 0 -> "as now"
    np.testing.assert_allclose(np.array(seen), expected, equal_nan=True)


def test_length_features_are_extra_columns(cfg, workload):
    g = forecast.offline_grid(workload, cfg)
    idx = np.arange(50)
    rate, both = (forecast.features(g, idx, cfg, v) for v in ("rate", "rate_length"))
    assert both.shape[1] > rate.shape[1]
    np.testing.assert_array_equal(both[:, :rate.shape[1]], rate)


def test_fast_trees_equal_scikit_learn():
    from sklearn.ensemble import HistGradientBoostingRegressor

    rng = np.random.default_rng(1)
    x = rng.normal(size=(2000, 6))
    x[::9, 2] = np.nan
    model = HistGradientBoostingRegressor(loss="quantile", quantile=0.9, max_iter=30).fit(
        x, x[:, 0] * np.nan_to_num(x[:, 2]) + rng.normal(size=2000))
    fast = forecast.FastTrees(model)
    np.testing.assert_allclose([fast.predict_one(row) for row in x[:200]], model.predict(x[:200]))


def test_pinball_charges_misses_by_the_quantile():
    y = np.array([10.0])
    assert forecast.pinball(y, np.array([8.0]), 0.9) == pytest.approx(1.8)    # under by 2, at 0.9 each
    assert forecast.pinball(y, np.array([12.0]), 0.9) == pytest.approx(0.2)   # over by 2, at 0.1 each
    s = forecast.score(np.array([1.0, 5.0]), np.array([2.0, 2.0]), 0.5)
    assert s["coverage"] == 0.5 and s["mean_over"] == 0.5 and s["mean_under"] == 1.5


def test_train_saves_models_that_load_and_refuse_changed_settings(tmp_path, monkeypatch, workload):
    sets = ["forecast.quantiles=[0.9]", "forecast.max_iter=5", "forecast.train_days=[0, 1]",
            "forecast.test_days=[0, 1]", "forecast.idle_keep_fraction=1"]
    cfg = load_config(sets=sets)
    monkeypatch.setattr(forecast, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(forecast, "load_workload", lambda cfg, start, duration: workload)
    report = forecast.train(cfg)
    assert [m["variant"] for m in report["models"]] == ["rate", "rate_length"]
    assert 0 <= report["models"][0]["coverage"] <= 1 and "0.9" in report["reactive"]
    f = forecast.Forecaster.load(cfg, "rate_length", 0.9)
    assert f.observe_and_predict(Observation(0.0, (), extra={
        "scrape_s": 0.0, "counters": dict.fromkeys(forecast.COUNTERS, 0), "in_system": 0})) > -1
    with pytest.raises(PasError, match="other settings"):
        forecast.Forecaster.load(load_config(sets=[*sets, "sim.replica.tpot_s=0.05"]), "rate", 0.9)
    with pytest.raises(PasError, match="pas forecast train"):
        forecast.Forecaster.load(cfg, "rate", 0.5)
    with pytest.raises(PasError, match="unknown forecaster"):
        forecast.Forecaster.load(cfg, "nope", 0.9)


def test_demand_feeds_the_target(cfg, workload):
    y = forecast.peak_ahead(demand_series(workload, cfg.sim.replica), cfg)
    assert y.max() > 0 and len(y) >= 3600 // 5
