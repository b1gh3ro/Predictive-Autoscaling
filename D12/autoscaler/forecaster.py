"""The load forecaster: how many requests will be in the system at the worst moment of the next minute?

WHY. A new replica helps only `startup_s` after it is ordered (about 50 s on a GPU). A
reactive autoscaler orders capacity for the load it sees now, so in a surge it is always one
startup time behind. Our controller orders capacity for the load forecast one minute ahead.

WHAT IS FORECAST. The peak, over the next `horizon_s` seconds, of the ideal load
(simulator.demand: the requests that would be in the system if each were served at once).
That is the same unit KEDA scales on (requests in the system), so the two are comparable:
KEDA divides the load now by a target per replica, we divide the forecast.

FROM WHAT. Only from what a controller can read from metrics every few seconds, each over
several trailing windows (5 s ... 15 min):
  request-rate features     arrivals per second; requests in the system now and recently
  sequence-length features  prompt tokens per second, mean prompt length, mean output length
                            of the requests that finished recently (a running request's
                            output length is unknown until it ends), and the load these imply.
                            A burst of long requests loads a replica far more than a burst of
                            short ones at the same request rate.
FEATURE_SETS names the two sets, so the benchmark can show what the length features add.

HOW. Gradient-boosted regression trees with the quantile loss, one model per quantile q.
The q = 0.9 model is trained to be at or above the true peak 90% of the time. Forecasting
too low costs slow requests, too high costs replicas; q is the knob between the two.
The model predicts the RATIO (peak + 1) / (load now + 1), not the peak: trees cannot predict
values larger than any they were trained on, but a ratio seen at 10 requests applies at 1000.

Training and live use run the same formulas (`_feature_columns`) on the same layout of data
(counters and the in-system count at every scrape), so the model is used on what it was
trained on.
"""

from __future__ import annotations

import math
import pickle
from pathlib import Path

import numpy as np

from autoscaler.settings import ROOT
from autoscaler.simulator import demand, service_s
from autoscaler.trace import Workload, load_days

FEATURE_SETS = {"rate": False, "rate_length": True}    # name -> also uses the sequence-length features?
# Models fitted on the inputs the controller really sees (live_training.py): name -> the feature formulas they use.
LIVE_SETS = {"rate_length_live": "rate_length", "mlp_live": "rate_length"}
COUNTERS = ("requests", "prompt_tokens", "completed", "generation_tokens")
LONGEST_FIXED_WINDOW_S = 900                            # the longest window `_feature_columns` always uses


# ---------------------------------------------------------------- features and target

def history_from_trace(workload: Workload, cfg) -> dict[str, np.ndarray]:
    """What a controller would have recorded over a whole stretch of the trace, if every request
    had been served at once: the four counters and the in-system count at every scrape time."""
    times = np.arange(0, workload.duration_s + 1e-9, cfg.metrics.scrape_interval_s)
    ends = workload.t + service_s(workload, cfg.replica)
    by_end = np.argsort(ends, kind="stable")
    arrived = np.searchsorted(workload.t, times, side="right")
    finished = np.searchsorted(ends[by_end], times, side="right")
    running_total = lambda values, count: np.concatenate(([0], np.cumsum(values)))[count]   # noqa: E731
    return {"requests": arrived, "prompt_tokens": running_total(workload.input_tokens, arrived),
            "completed": finished, "generation_tokens": running_total(workload.output_tokens[by_end], finished),
            "in_system": arrived - finished}


def _feature_columns(cfg, feature_set: str, in_system_now, increase, recent_max, divide) -> list:
    """The feature formulas, written once. The helpers hide whether a value is a whole column
    (training: arrays) or one number (the running controller):
      increase(key, w)   how much counter `key` grew over the last w seconds
      recent_max(w)      highest in-system count of the last w seconds
      divide(a, b)       a / b, or NaN ("unknown") where b is 0
    """
    rc = cfg.replica
    cols = [in_system_now, recent_max(30), recent_max(120)]
    cols += [increase("requests", w) / w for w in cfg.forecast.windows_s]               # arrivals per second
    if FEATURE_SETS[feature_set]:
        mean_output = {w: divide(increase("generation_tokens", w), increase("completed", w)) for w in (60, 300, 900)}
        cols += [increase("prompt_tokens", w) / w for w in cfg.forecast.windows_s]      # prompt tokens per second
        cols += [divide(increase("prompt_tokens", w), increase("requests", w)) for w in (30, 300)]   # mean prompt length
        cols += list(mean_output.values())                                              # mean output length
        # The load these imply: arrivals per second x the seconds one such request takes alone.
        for w in (15, 60, 300):
            rate, prompt_rate = increase("requests", w) / w, increase("prompt_tokens", w) / w
            cols.append(rc.prefill_base_s * rate + rc.prefill_s_per_token * prompt_rate
                        + rc.tpot_s * rate * mean_output[300])
    return cols


def features_from_history(history: dict[str, np.ndarray], cfg, feature_set: str) -> np.ndarray:
    """One row of features for every scrape of a recorded history (used for training)."""
    step = cfg.metrics.scrape_interval_s
    idx = np.arange(len(history["requests"]))
    back = lambda k: np.maximum(idx - k, 0)     # noqa: E731 -- before the history began, counters were as at its start
    in_system = history["in_system"]
    with np.errstate(divide="ignore", invalid="ignore"):
        cols = _feature_columns(
            cfg, feature_set, in_system,
            increase=lambda key, w: history[key] - history[key][back(w // step)],
            recent_max=lambda w: np.max([in_system[back(k)] for k in range(w // step + 1)], axis=0),
            divide=lambda a, b: a / b)
    return np.column_stack(cols).astype(float)


def peak_ahead(demand_per_second: np.ndarray, cfg) -> np.ndarray:
    """For every scrape time t: the highest demand during the `horizon_s` seconds after t.
    This is the target the models learn to predict."""
    h, step = cfg.forecast.horizon_s, cfg.metrics.scrape_interval_s
    padded = np.concatenate((demand_per_second, np.zeros(h)))
    return np.lib.stride_tricks.sliding_window_view(padded, h).max(axis=1)[::step]


def dataset(cfg, days, feature_set: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(features, load now, true peak ahead) at every scrape of the given trace days."""
    workload = load_days(cfg, days[0], days[1])
    history = history_from_trace(workload, cfg)
    y = peak_ahead(demand(workload, cfg.replica), cfg)
    n = min(len(y), len(history["requests"]))
    return features_from_history(history, cfg, feature_set)[:n], history["in_system"][:n].astype(float), y[:n]


def check_windows(cfg) -> None:
    """Refuse window settings under which training and live use would compute different features."""
    step, windows = cfg.metrics.scrape_interval_s, cfg.forecast.windows_s
    if any(w % step for w in windows) or max(windows) < LONGEST_FIXED_WINDOW_S:
        raise SystemExit(f"forecast.windows_s must be multiples of the scrape interval ({step} s) "
                         f"and reach at least {LONGEST_FIXED_WINDOW_S} s")


# ---------------------------------------------------------------- scoring

def pinball_loss(y: np.ndarray, predicted: np.ndarray, q: float) -> float:
    """The quantile loss: a forecast that is too low costs q per unit, too high costs 1 - q.
    Lower is better; it is lowest for the true q-quantile, so it both trains and scores the models."""
    d = y - predicted
    return float(np.mean(np.maximum(q * d, (q - 1) * d)))


def score(y: np.ndarray, predicted: np.ndarray, q: float) -> dict:
    return {"pinball": pinball_loss(y, predicted, q),
            "coverage": float(np.mean(predicted >= y)),                    # should be close to q
            "mean_over": float(np.mean(np.maximum(predicted - y, 0))),     # capacity ordered but not needed
            "mean_under": float(np.mean(np.maximum(y - predicted, 0)))}    # load that was not provisioned for


# ---------------------------------------------------------------- training

def model_path(cfg, feature_set: str, quantile: float) -> Path:
    return ROOT / "data" / "forecasters" / f"h{cfg.forecast.horizon_s}" / f"{feature_set}-q{quantile:g}.pkl"


def _fingerprint(cfg) -> dict:
    """What the features and the target are computed from. A saved model is refused if any of
    this has changed since it was fitted (it would silently be used on different inputs)."""
    return {"horizon_s": cfg.forecast.horizon_s, "windows_s": cfg.forecast.windows_s,
            "scrape_interval_s": cfg.metrics.scrape_interval_s, "replica": vars(cfg.replica)}


def train(cfg) -> dict:
    """Fit one model per (feature set, quantile) on the training days and score each on the
    test days. Returns the report, which also scores "the load stays as now": the assumption
    a reactive autoscaler makes."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    fc = cfg.forecast
    check_windows(cfg)
    report = {"horizon_s": fc.horizon_s, "train_days": fc.train_days, "test_days": fc.test_days, "models": []}
    for feature_set in FEATURE_SETS:
        x, now, y = dataset(cfg, fc.train_days, feature_set)
        # Nights are long and empty: keep only a share of the moments with nothing in sight.
        # The same random share for both feature sets, so they are fitted on the same moments.
        rng = np.random.default_rng(cfg.seed)
        keep = (now > 0) | (y > 0) | (rng.random(len(y)) < fc.idle_keep_fraction)
        x, ratio = x[keep], np.log((y[keep] + 1) / (now[keep] + 1))
        x_test, now_test, y_test = dataset(cfg, fc.test_days, feature_set)
        busy = (now_test > 0) | (y_test > 0)      # scored where there is load: idle moments are trivially right
        if "reactive" not in report:
            report.update(train_rows=int(keep.sum()), test_rows=int(busy.sum()),
                          reactive={f"{q:g}": score(y_test[busy], now_test[busy], q) for q in fc.quantiles})
        for q in fc.quantiles:
            model = HistGradientBoostingRegressor(
                loss="quantile", quantile=q, max_iter=fc.max_iter, learning_rate=fc.learning_rate,
                max_leaf_nodes=fc.max_leaf_nodes, random_state=cfg.seed).fit(x, ratio)
            predicted = (now_test + 1) * np.exp(model.predict(x_test)) - 1
            path = model_path(cfg, feature_set, q)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pickle.dumps({"model": model, "fingerprint": _fingerprint(cfg)}))
            row = {"features": feature_set, "quantile": q, **score(y_test[busy], predicted[busy], q)}
            report["models"].append(row)
            print(f"  {feature_set:12s} q={q:<5g} pinball {row['pinball']:.3f}  coverage {row['coverage']:.1%}  "
                  f"over {row['mean_over']:.2f}  under {row['mean_under']:.2f}", flush=True)
    return report


# ---------------------------------------------------------------- live use

class FastTrees:
    """The fitted trees, flattened into arrays, to predict ONE row quickly.

    scikit-learn's own predict is built for big batches: for a single row it needs ~2.5 ms,
    and a controller asks once per scrape (240,000 times in a simulated fortnight). Here
    all trees are walked at the same time: every tree starts at its root, and each step
    moves every tree one level down (left if the feature is <= the node's threshold, or if
    it is missing and the node says so) until all have reached a leaf. The prediction is a
    base value plus the leaves' values. A test checks it equals scikit-learn's result.
    """

    def __init__(self, model):
        trees = [stage[0].nodes for stage in model._predictors]
        offsets = np.cumsum([0] + [len(t) for t in trees[:-1]])
        nodes = np.concatenate(trees)
        shift = np.repeat(offsets, [len(t) for t in trees])     # node numbers are per tree: make them global
        self.roots = offsets
        self.left, self.right = nodes["left"] + shift, nodes["right"] + shift
        self.feature, self.threshold = nodes["feature_idx"], nodes["num_threshold"]
        self.missing_left, self.leaf, self.value = nodes["missing_go_to_left"] == 1, nodes["is_leaf"] == 1, nodes["value"]
        self.base = float(model._baseline_prediction[0, 0])

    def predict_one(self, row: np.ndarray) -> float:
        at = self.roots
        while True:
            inner = ~self.leaf[at]
            if not inner.any():
                return self.base + float(self.value[at].sum())
            x = row[self.feature[at]]
            go_left = np.where(np.isnan(x), self.missing_left[at], x <= self.threshold[at])
            at = np.where(inner, np.where(go_left, self.left[at], self.right[at]), at)


class Forecaster:
    """A fitted model plus the recent history it needs, fed one Observation at a time."""

    def __init__(self, cfg, feature_set: str, model, predictor=None):
        check_windows(cfg)
        # predictor: anything with predict_one(row) -> ratio; by default the fitted trees.
        self.cfg, self.feature_set, self.trees = cfg, feature_set, predictor or FastTrees(model)
        self.step = cfg.metrics.scrape_interval_s
        self.rows = max(cfg.forecast.windows_s) // self.step + 1      # history needed by the longest window
        self.history = {key: [] for key in (*COUNTERS, "in_system")}
        self.last_scrape = None
        self.prediction = 0.0

    @classmethod
    def load(cls, cfg, feature_set: str, quantile: float) -> Forecaster:
        if feature_set not in FEATURE_SETS and feature_set not in LIVE_SETS:
            raise SystemExit(f"unknown feature set {feature_set!r} (available: {', '.join([*FEATURE_SETS, *LIVE_SETS])})")
        path = model_path(cfg, feature_set, quantile)
        if not path.exists():
            raise SystemExit(f"no fitted forecaster at {path}\nrun: uv run python -m autoscaler train")
        saved = pickle.loads(path.read_bytes())   # our own file, written by train() above
        if saved["fingerprint"] != _fingerprint(cfg):
            raise SystemExit(f"{path} was fitted with other settings (horizon, windows, scrape interval or "
                             "replica speed); run: uv run python -m autoscaler train")
        if saved.get("kind") == "mlp":                   # a small neural network (mlp_forecaster.py)
            from autoscaler.mlp_forecaster import MlpPredictor

            return cls(cfg, LIVE_SETS[feature_set], None, MlpPredictor(saved))
        return cls(cfg, LIVE_SETS.get(feature_set, feature_set), saved["model"])

    def predict(self, obs) -> float:
        """The forecast peak of requests in the system over the next horizon. It is recomputed
        whenever the observation carries a new scrape."""
        if obs.scrape_s != self.last_scrape:
            self.last_scrape = obs.scrape_s
            h = self.history
            for key in COUNTERS:
                h[key].append(obs.counters[key])
            h["in_system"].append(obs.in_system)
            if len(h["in_system"]) > self.rows:
                for values in h.values():
                    del values[0]
            # The same formulas as in training, on single numbers.
            row = _feature_columns(
                self.cfg, self.feature_set, h["in_system"][-1],
                increase=lambda key, w: h[key][-1] - h[key][max(len(h[key]) - 1 - w // self.step, 0)],
                recent_max=lambda w: max(h["in_system"][-(w // self.step + 1):]),
                divide=lambda a, b: a / b if b else math.nan)
            ratio = self.trees.predict_one(np.array(row, dtype=float))
            self.prediction = (h["in_system"][-1] + 1) * math.exp(ratio) - 1
        return self.prediction
