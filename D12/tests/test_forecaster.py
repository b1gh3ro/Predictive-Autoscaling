"""The forecaster: training and live use must compute the same features; the fast predictor must equal scikit-learn."""

import numpy as np
import pytest

from autoscaler import forecaster
from autoscaler.policies import Observation
from autoscaler.settings import load_settings
from autoscaler.trace import Workload


@pytest.fixture
def workload():
    rng = np.random.default_rng(0)
    return Workload(np.sort(rng.uniform(0, 3000, 900)), rng.integers(1, 2000, 900), rng.integers(1, 400, 900), 3600.0)


@pytest.mark.parametrize("feature_set", list(forecaster.FEATURE_SETS))
def test_live_use_computes_the_training_features(workload, feature_set, monkeypatch):
    """Feed a recorded history to a Forecaster one scrape at a time: every row it builds must
    equal the row computed for training."""
    cfg = load_settings()
    history = forecaster.history_from_trace(workload, cfg)
    expected = forecaster.features_from_history(history, cfg, feature_set)
    rows = []

    class Spy:
        def predict_one(self, row):
            rows.append(row)
            return 0.0

    monkeypatch.setattr(forecaster, "FastTrees", lambda model: Spy())
    live = forecaster.Forecaster(cfg, feature_set, None)
    for k in range(len(history["requests"])):
        counters = {key: int(history[key][k]) for key in forecaster.COUNTERS}
        live.predict(Observation(k * 5.0, k * 5.0, 1, int(history["in_system"][k]), counters))
    np.testing.assert_allclose(np.array(rows), expected, equal_nan=True)


def test_fast_trees_equal_scikit_learn():
    from sklearn.ensemble import HistGradientBoostingRegressor

    rng = np.random.default_rng(1)
    x = rng.normal(size=(2000, 6))
    x[::9, 2] = np.nan
    model = HistGradientBoostingRegressor(loss="quantile", quantile=0.9, max_iter=30).fit(
        x, x[:, 0] * np.nan_to_num(x[:, 2]) + rng.normal(size=2000))
    fast = forecaster.FastTrees(model)
    np.testing.assert_allclose([fast.predict_one(row) for row in x[:200]], model.predict(x[:200]))


def test_the_target_looks_only_forward():
    cfg = load_settings()                                # horizon 60 s, one value per 5 s
    d = np.zeros(300)
    d[100] = 7
    y = forecaster.peak_ahead(d, cfg)
    assert y[9] == 7 and y[20] == 7                      # from t = 45, second 100 is within the next 60 s
    assert y[8] == 0 and y[21] == 0


def test_pinball_loss_charges_misses_by_the_quantile():
    y = np.array([10.0])
    assert forecaster.pinball_loss(y, np.array([8.0]), 0.9) == pytest.approx(1.8)    # 2 too low, at 0.9 each
    assert forecaster.pinball_loss(y, np.array([12.0]), 0.9) == pytest.approx(0.2)   # 2 too high, at 0.1 each


def test_mlp_predictor_is_two_relu_layers_and_stays_in_the_training_range():
    import numpy as np

    from autoscaler.mlp_forecaster import MlpPredictor

    eye = np.eye(2)
    saved = {"mean": np.zeros(2), "std": np.ones(2), "lo": -1.0, "hi": 1.0,
             "layers": [(eye, np.zeros(2)), (eye, np.zeros(2)), (np.array([[1.0, 1.0]]), np.zeros(1))]}
    p = MlpPredictor(saved)
    assert p.predict_one(np.array([0.2, -5.0])) == 0.2          # ReLU drops the negative input
    assert p.predict_one(np.array([np.nan, 0.3])) == 0.3        # missing becomes 0 after scaling
    assert p.predict_one(np.array([4.0, 4.0])) == 1.0           # capped at the training range
