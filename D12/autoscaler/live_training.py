"""Train the forecaster on the inputs the controller really sees.

The first forecaster (forecaster.train) is fitted on an IDEAL history: every request served at
once, alone. Running, the controller sees the REAL system, where requests wait in queues when
replicas are short. Then "requests in the system" and its recent maximum are higher than anything
seen in training (we measured +34% and +50% on average), and the model reads a queue as a
coming surge: during queueing its forecast was about 3x the true peak, so it ordered far too
many replicas.

The fix: run the controller in the simulator over the training days, record the feature row it
computed at every scrape, and fit the models on those rows. The target is unchanged (the ideal
peak of the next minute), so the model learns what a queue really means for the coming load.
Only the training days are simulated; the test days stay unseen.
"""

from __future__ import annotations

import pickle
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from autoscaler import forecaster
from autoscaler.policies import build_policy
from autoscaler.settings import load_settings
from autoscaler.simulator import Simulation
from autoscaler.trace import load_days

NAME = "rate_length_live"
CHUNK_DAYS = 5          # the training days are simulated in chunks, in parallel


def _record(args):
    """Simulate our controller (first forecaster, quantile 0.9) on some days; return the feature
    row and requests-in-system at every scrape, and the scrape index."""
    overrides, days = args
    cfg = load_settings(overrides)
    rows, times, state = [], [], {}
    original_predict, original_one = forecaster.Forecaster.predict, forecaster.FastTrees.predict_one

    def predict(self, obs):
        state["t"] = obs.scrape_s
        return original_predict(self, obs)

    def predict_one(self, row):
        rows.append(row.copy())
        times.append(state["t"])
        return original_one(self, row)

    forecaster.Forecaster.predict, forecaster.FastTrees.predict_one = predict, predict_one
    Simulation(cfg, build_policy(cfg), load_days(cfg, *days)).run()
    return days, np.array(rows), np.round(np.array(times) / cfg.metrics.scrape_interval_s).astype(int)


def recorded_rows(cfg, overrides: list[str], days) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(feature rows the controller computed, requests in the system it saw, true ideal peak ahead)
    at every scrape of `days`, from simulating our first controller there. Cached on disk, since
    both the trees and the MLP are fitted on the same recording."""
    cache = forecaster.model_path(cfg, NAME, 0.9).parent / f"live_rows_days{days[0]}-{days[1]}.npz"
    if cache.exists():
        z = np.load(cache)
        return z["x"], z["now"], z["y"]
    base = [*overrides, "policy.name=predictive", "policy.predictive.features=rate_length", "policy.predictive.quantile=0.9"]
    chunks = [[d, min(d + CHUNK_DAYS, days[1])] for d in range(days[0], days[1], CHUNK_DAYS)]
    print(f"SIMULATED: recording what the controller sees on days {days} ({len(chunks)} chunks) ...", flush=True)
    xs, nows, ys = [], [], []
    with ProcessPoolExecutor(min(len(chunks), cfg.benchmark.workers)) as pool:
        for chunk, rows, idx in pool.map(_record, [(base, c) for c in chunks]):
            _, _, y = forecaster.dataset(cfg, chunk, "rate_length")
            ok = idx < len(y)
            xs.append(rows[ok])
            nows.append(rows[ok, 0])
            ys.append(y[idx[ok]])
            print(f"  days {chunk}: {ok.sum()} scrapes recorded", flush=True)
    x, now, y = np.concatenate(xs), np.concatenate(nows), np.concatenate(ys)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache, x=x, now=now, y=y)
    return x, now, y


def train(cfg, overrides: list[str]) -> dict:
    from sklearn.ensemble import HistGradientBoostingRegressor

    fc = cfg.forecast
    x, now, y = recorded_rows(cfg, overrides, fc.train_days)
    rng = np.random.default_rng(cfg.seed)
    keep = (now > 0) | (y > 0) | (rng.random(len(y)) < fc.idle_keep_fraction)
    x, ratio = x[keep], np.log((y[keep] + 1) / (now[keep] + 1))
    for q in fc.quantiles:
        model = HistGradientBoostingRegressor(
            loss="quantile", quantile=q, max_iter=fc.max_iter, learning_rate=fc.learning_rate,
            max_leaf_nodes=fc.max_leaf_nodes, random_state=cfg.seed).fit(x, ratio)
        path = forecaster.model_path(cfg, NAME, q)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pickle.dumps({"model": model, "fingerprint": forecaster._fingerprint(cfg)}))
        print(f"  fitted q={q:g} -> {path.name}", flush=True)
    return {"train_rows": int(keep.sum())}
