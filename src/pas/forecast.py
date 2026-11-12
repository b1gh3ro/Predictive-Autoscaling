"""The load forecaster: how many requests will be in the system at the worst moment of the next minute?

Why forecast at all: a new replica helps only `startup_s` after it is ordered
(~50 s on a GPU). A reactive autoscaler orders capacity for the load it sees
now, so during a surge it is always one startup time behind. The predictive
controller (policies.PredictivePolicy) orders capacity for the load forecast
`forecast.horizon_s` ahead instead.

WHAT IS FORECAST. The target is the peak, over the next horizon, of the ideal
concurrency (sim.engine.demand_series: the requests that would be in the
system if each were served at once). It is in the same unit as KEDA's signal,
requests in the system, so "replicas = ceil(load / target per replica)"
applies to both: KEDA uses the load now, we use the forecast.

FROM WHAT. Only from what a controller can read from the servers' metrics, at
the scrape interval, over several trailing windows (forecast.windows_s):
  request-rate features     arrivals per second; requests in the system now and recently
  sequence-length features  prompt tokens per second, mean prompt length, mean output length of
                            the requests that finished recently (the output length of a running
                            request is unknown until it ends), and the offered load these imply:
                            a burst of long requests loads a replica far more than a burst of
                            short ones at the same request rate.
VARIANTS names the two feature sets, so the benchmark can show what the
length features add.

HOW. Gradient-boosted regression trees with the quantile ("pinball") loss, one
model per quantile q: the q = 0.9 model is trained to be at or above the true
peak 90% of the time. Under-forecasting costs SLO violations and
over-forecasting costs replicas, so q is the knob that trades one for the
other. The model predicts the ratio (peak + 1) / (load now + 1), not the peak
itself: trees cannot predict values above those seen in training, but a
ratio seen at 10 requests applies at 1000.

Training and use share one function, `features`, over one data layout (the
history "grid": counters and the in-system gauge at every scrape), so the
model is used on exactly what it was trained on.
"""

from __future__ import annotations

import math
import pickle
from pathlib import Path

import numpy as np

from pas.config import REPO_ROOT, Config
from pas.interfaces import Observation
from pas.sim.engine import demand_series, service_s
from pas.trace import Workload, load_workload
from pas.util import PasError

VARIANTS = {"rate": False, "rate_length": True}   # name -> uses the sequence-length features?
# Windows (seconds) some features are always computed over, besides forecast.windows_s.
LONGEST_FIXED_WINDOW_S = 900
COUNTERS = ("requests", "prompt_tokens", "completed", "generation_tokens")
DAY_S = 86400


def offline_grid(workload: Workload, cfg: Config) -> dict[str, np.ndarray]:
    """The history a controller would have recorded over a whole trace window, had every request
    been served at once: the four counters and the in-system gauge at every scrape time."""
    step = cfg.cluster.scrape_interval_s
    times = np.arange(0, workload.duration_s + 1e-9, step)
    ends = workload.t + service_s(workload, cfg.sim.replica)
    by_end = np.argsort(ends, kind="stable")
    arrived = np.searchsorted(workload.t, times, side="right")
    finished = np.searchsorted(ends[by_end], times, side="right")
    total = lambda values, count: np.concatenate(([0], np.cumsum(values)))[count]   # noqa: E731
    return {"requests": arrived, "prompt_tokens": total(workload.input_tokens, arrived),
            "completed": finished, "generation_tokens": total(workload.output_tokens[by_end], finished),
            "in_system": arrived - finished}


def check_windows(cfg: Config) -> None:
    """The history kept by a running Forecaster is sized by the longest configured window, and
    windows are counted in whole scrapes: refuse settings under which training and the running
    controller would silently compute different features."""
    step, windows = cfg.cluster.scrape_interval_s, cfg.forecast.windows_s
    if any(w % step for w in windows) or max(windows) < LONGEST_FIXED_WINDOW_S:
        raise PasError(f"forecast.windows_s must be multiples of cluster.scrape_interval_s ({step} s) "
                       f"and reach at least {LONGEST_FIXED_WINDOW_S} s")


def _columns(cfg: Config, variant: str, in_system_now, over, recent_max, divide) -> list:
    """The feature formulas, written once. The four helpers hide whether a value is a whole
    column (training: numpy arrays) or a single number (the running controller):
      over(key, w)    increase of counter `key` over the last w seconds
      recent_max(w)   highest in-system gauge of the last w seconds
      divide(a, b)    a / b, or NaN ("unknown") where b is 0, e.g. no request finished in the window
    """
    model = cfg.sim.replica
    cols = [in_system_now, recent_max(30), recent_max(120)]
    cols += [over("requests", w) / w for w in cfg.forecast.windows_s]
    if VARIANTS[variant]:
        mean_out = {w: divide(over("generation_tokens", w), over("completed", w)) for w in (60, 300, 900)}
        cols += [over("prompt_tokens", w) / w for w in cfg.forecast.windows_s]
        cols += [divide(over("prompt_tokens", w), over("requests", w)) for w in (30, 300)]
        cols += list(mean_out.values())
        # Offered load in requests-in-system: arrival rate x the time one such request takes alone.
        for w in (15, 60, 300):
            rate, prompt_rate = over("requests", w) / w, over("prompt_tokens", w) / w
            cols.append(model.prefill_base_s * rate + model.prefill_s_per_token * prompt_rate
                        + model.tpot_s * rate * mean_out[300])
    return cols


def features(grid: dict[str, np.ndarray], idx: np.ndarray, cfg: Config, variant: str) -> np.ndarray:
    """One row of features per grid index in `idx` (see the module docstring for what they mean)."""
    step = cfg.cluster.scrape_interval_s
    before = lambda k: np.maximum(idx - k, 0)   # noqa: E731 -- before the history began, counters were as at its start
    in_system = grid["in_system"]
    with np.errstate(divide="ignore", invalid="ignore"):
        cols = _columns(
            cfg, variant, in_system[idx],
            over=lambda key, w: grid[key][idx] - grid[key][before(w // step)],
            recent_max=lambda w: np.max([in_system[before(k)] for k in range(w // step + 1)], axis=0),
            divide=lambda a, b: a / b)
    return np.column_stack(cols).astype(float)


def reference(grid: dict[str, np.ndarray], idx: np.ndarray) -> np.ndarray:
    """The load "now" that forecasts are expressed relative to: requests in the system at the last scrape."""
    return grid["in_system"][idx].astype(float)


def peak_ahead(demand: np.ndarray, cfg: Config) -> np.ndarray:
    """For every scrape time t: the highest demand during the `horizon_s` seconds after t (the target)."""
    h, step = cfg.forecast.horizon_s, cfg.cluster.scrape_interval_s
    padded = np.concatenate((demand, np.zeros(h)))
    return np.lib.stride_tricks.sliding_window_view(padded, h).max(axis=1)[::step]


def dataset(cfg: Config, days: tuple[int, int], variant: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(features, load now, true peak ahead) at every scrape of the given days of the trace."""
    workload = load_workload(cfg, days[0] * DAY_S, (days[1] - days[0]) * DAY_S)
    grid = offline_grid(workload, cfg)
    y = peak_ahead(demand_series(workload, cfg.sim.replica), cfg)
    n = min(len(y), len(grid["requests"]))
    idx = np.arange(n)
    return features(grid, idx, cfg, variant), reference(grid, idx), y[:n]


def model_path(cfg: Config, variant: str, quantile: float) -> Path:
    return REPO_ROOT / cfg.forecast.models_dir / f"h{cfg.forecast.horizon_s}" / f"{variant}-q{quantile:g}.pkl"


def _fingerprint(cfg: Config) -> dict:
    """What the features and the target are computed from: a model is refused if any of it has
    changed since it was fitted. (Not the training days or the tree settings: refitting with
    those changed simply replaces the model.)"""
    return {"horizon_s": cfg.forecast.horizon_s, "windows_s": cfg.forecast.windows_s,
            "scrape_interval_s": cfg.cluster.scrape_interval_s, "replica_model": cfg.sim.replica.model_dump()}


def pinball(y: np.ndarray, predicted: np.ndarray, q: float) -> float:
    """The quantile loss: under-forecasts cost q per unit, over-forecasts 1 - q. Lower is better,
    and it is lowest for the true q-quantile, which is why it both trains and scores the models."""
    d = y - predicted
    return float(np.mean(np.maximum(q * d, (q - 1) * d)))


def score(y: np.ndarray, predicted: np.ndarray, q: float) -> dict:
    return {"pinball": pinball(y, predicted, q),
            "coverage": float(np.mean(predicted >= y)),              # should be close to q
            "mean_over": float(np.mean(np.maximum(predicted - y, 0))),    # capacity ordered but not needed
            "mean_under": float(np.mean(np.maximum(y - predicted, 0)))}   # load that was not provisioned for


def train(cfg: Config) -> dict:
    """Fit one model per (variant, quantile) on the training days; score each on the test days.

    Returns the report (also the judgement of "reactive": forecasting that the
    peak ahead equals the load now, which is what a reactive autoscaler assumes).
    """
    from sklearn.ensemble import HistGradientBoostingRegressor

    fc = cfg.forecast
    check_windows(cfg)
    report = {"horizon_s": fc.horizon_s, "train_days": fc.train_days, "test_days": fc.test_days,
              "models": []}
    for variant in VARIANTS:
        x, ref, y = dataset(cfg, fc.train_days, variant)
        # Nights are long and empty: keep only a share of the moments with nothing in sight.
        # Seeded per variant, so both variants are fitted on the same moments.
        rng = np.random.default_rng(cfg.experiment.seed)
        keep = (ref > 0) | (y > 0) | (rng.random(len(y)) < fc.idle_keep_fraction)
        x, ratio = x[keep], np.log((y[keep] + 1) / (ref[keep] + 1))
        xt, ref_t, yt = dataset(cfg, fc.test_days, variant)
        busy = (ref_t > 0) | (yt > 0)          # scored where there is load: idle moments are trivially right
        if "reactive" not in report:
            report.update(train_rows=int(keep.sum()), test_rows=int(busy.sum()),
                          reactive={f"{q:g}": score(yt[busy], ref_t[busy], q) for q in fc.quantiles})
        for q in fc.quantiles:
            # max_iter is an upper limit: with this many rows scikit-learn holds out 10% of
            # them and stops adding trees when that share stops improving (early stopping).
            model = HistGradientBoostingRegressor(
                loss="quantile", quantile=q, max_iter=fc.max_iter, learning_rate=fc.learning_rate,
                max_leaf_nodes=fc.max_leaf_nodes, random_state=cfg.experiment.seed).fit(x, ratio)
            predicted = (ref_t + 1) * np.exp(model.predict(xt)) - 1
            path = model_path(cfg, variant, q)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pickle.dumps({"model": model, "fingerprint": _fingerprint(cfg)}))
            row = {"variant": variant, "quantile": q, **score(yt[busy], predicted[busy], q)}
            report["models"].append(row)
            print(f"  {variant:12s} q={q:<5g} pinball {row['pinball']:.3f}  coverage {row['coverage']:.1%}  "
                  f"over {row['mean_over']:.2f}  under {row['mean_under']:.2f}")
    return report


class FastTrees:
    """The fitted trees, flattened into arrays, to predict ONE row quickly.

    scikit-learn's predict is built for big batches: for a single row it spends
    ~2.5 ms on checks and thread start-up, and a controller asks once per scrape
    (240,000 times in a simulated fortnight). Here all trees are walked at once
    with numpy: every tree starts at its root, and each step moves every tree
    one level down (left if the feature is <= the node's threshold, or missing
    and the node says so) until all have reached a leaf. The prediction is the
    baseline plus the leaves' values; tests check it equals scikit-learn's.
    """

    def __init__(self, model):
        trees = [stage[0].nodes for stage in model._predictors]
        offsets = np.cumsum([0] + [len(t) for t in trees[:-1]])
        nodes = np.concatenate(trees)
        shift = np.repeat(offsets, [len(t) for t in trees])      # node numbers are per tree: make them global
        self.roots = offsets
        self.left, self.right = nodes["left"] + shift, nodes["right"] + shift
        self.feature, self.threshold = nodes["feature_idx"], nodes["num_threshold"]
        self.missing_left, self.leaf, self.value = nodes["missing_go_to_left"] == 1, nodes["is_leaf"] == 1, nodes["value"]
        self.baseline = float(model._baseline_prediction[0, 0])

    def predict_one(self, row: np.ndarray) -> float:
        at = self.roots
        while True:
            inner = ~self.leaf[at]
            if not inner.any():
                return self.baseline + float(self.value[at].sum())
            x = row[self.feature[at]]
            go_left = np.where(np.isnan(x), self.missing_left[at], x <= self.threshold[at])
            at = np.where(inner, np.where(go_left, self.left[at], self.right[at]), at)


class Forecaster:
    """A fitted model plus the history it needs, fed one Observation at a time by the controller."""

    def __init__(self, cfg: Config, variant: str, model):
        check_windows(cfg)
        self.cfg, self.variant, self.model = cfg, variant, FastTrees(model)
        self.step = cfg.cluster.scrape_interval_s
        self.rows = max(cfg.forecast.windows_s) // self.step + 1     # history needed by the longest window
        self.history = {key: [] for key in (*COUNTERS, "in_system")}
        self.last_scrape = None
        self.prediction = 0.0

    @classmethod
    def load(cls, cfg: Config, variant: str, quantile: float) -> Forecaster:
        if variant not in VARIANTS:
            raise PasError(f"unknown forecaster variant {variant!r} (available: {', '.join(VARIANTS)})")
        path = model_path(cfg, variant, quantile)
        if not path.exists():
            raise PasError(f"no fitted forecaster at {path}\nrun: uv run pas forecast train  (with the same config)")
        saved = pickle.loads(path.read_bytes())   # our own file, written by train() above
        if saved["fingerprint"] != _fingerprint(cfg):
            raise PasError(f"{path} was fitted with other settings (horizon, windows, scrape interval or "
                           "replica model); run: uv run pas forecast train")
        return cls(cfg, variant, saved["model"])

    def observe_and_predict(self, obs: Observation) -> float:
        """The forecast peak of requests in the system over the next horizon (recomputed per new scrape)."""
        if obs.extra["scrape_s"] != self.last_scrape:
            self.last_scrape = obs.extra["scrape_s"]
            h = self.history
            for key in COUNTERS:
                h[key].append(obs.extra["counters"][key])
            h["in_system"].append(obs.extra["in_system"])
            if len(h["in_system"]) > self.rows:
                for values in h.values():
                    del values[0]
            # The same formulas as in training, on single numbers (plain Python: ~10x faster than
            # numpy for one row). tests/test_forecast.py checks both routes give the same row.
            row = _columns(
                self.cfg, self.variant, h["in_system"][-1],
                over=lambda key, w: h[key][-1] - h[key][max(len(h[key]) - 1 - w // self.step, 0)],
                recent_max=lambda w: max(h["in_system"][-(w // self.step + 1):]),
                divide=lambda a, b: a / b if b else math.nan)
            ratio = self.model.predict_one(np.array(row, dtype=float))
            self.prediction = (h["in_system"][-1] + 1) * math.exp(ratio) - 1
        return self.prediction
