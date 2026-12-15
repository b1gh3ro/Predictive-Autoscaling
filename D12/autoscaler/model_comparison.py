"""Would another kind of model forecast better? The same question, the same data, other models.

Every model here predicts the same thing as our forecaster: the busiest moment of the next
horizon (60 s), as the ratio log((peak + 1) / (now + 1)), at quantile 0.9 ("high enough 90%
of the time"), trained with the same quantile (pinball) loss on the same days 0-39, and scored
on the same unseen days 47-60. Days 40-46 pick each network's best training epoch.

  next minute = now     what a reactive autoscaler assumes (no model)
  linear                one weighted sum of the 25 features
  MLP                   a small neural network on the 25 features (2 hidden layers of 64)
  LSTM                  a recurrent network that reads the raw history itself: the last 15 min,
                        one step per 5 s scrape (arrivals, prompt tokens, completions, output
                        tokens, requests in the system), no hand-made features
  gradient-boosted trees   our forecaster (the saved model, not refitted)

Needs PyTorch:  uv sync --extra deep ; then  uv run python -m autoscaler compare-models  (~15 min)
"""

from __future__ import annotations

import json
import pickle
import time

import numpy as np

from autoscaler import forecaster
from autoscaler.simulator import demand
from autoscaler.trace import load_days

FEATURES = "rate_length"
SEQ_STEPS = 180                 # LSTM input: the last 180 scrapes = 15 min, as long as our longest feature window
EPOCHS, BATCH = 8, 2048


def _sequences(cfg, days):
    """Per-scrape raw signals of the given days: (steps, 5) array, log-scaled, plus now and the target."""
    workload = load_days(cfg, days[0], days[1])
    h = forecaster.history_from_trace(workload, cfg)
    y = forecaster.peak_ahead(demand(workload, cfg.replica), cfg)
    n = min(len(y), len(h["requests"]))
    per_step = [np.diff(h[k][:n], prepend=h[k][0]) for k in forecaster.COUNTERS]   # what happened in each 5 s
    signals = np.log1p(np.column_stack([*per_step, h["in_system"][:n]]).astype(np.float32))
    return signals, h["in_system"][:n].astype(float), y[:n]


def _windows(signals, rows):
    """The SEQ_STEPS rows of history ending at each row in `rows` (zeros before the data starts)."""
    padded = np.concatenate([np.zeros((SEQ_STEPS - 1, signals.shape[1]), np.float32), signals])
    return np.stack([padded[r:r + SEQ_STEPS] for r in rows])


def _fit(net, make_batch, n_train, val_x, val_y, q, seed):
    """Train with the pinball loss; keep the epoch that is best on the tuning days."""
    import torch

    torch.manual_seed(seed)
    opt = torch.optim.Adam(net.parameters(), lr=1e-3)
    pinball = lambda p, t: torch.mean(torch.maximum(q * (t - p), (q - 1) * (t - p)))   # noqa: E731
    best, best_state, rng = float("inf"), None, np.random.default_rng(seed)
    for epoch in range(EPOCHS):
        net.train()
        for batch in np.array_split(rng.permutation(n_train), max(n_train // BATCH, 1)):
            xb, yb = make_batch(batch)
            opt.zero_grad()
            pinball(net(xb).squeeze(-1), yb).backward()
            opt.step()
        net.eval()
        with torch.no_grad():
            val = float(np.mean([pinball(net(xv).squeeze(-1), yv).item() for xv, yv in zip(val_x, val_y, strict=True)]))
        print(f"    epoch {epoch + 1}: tuning-days loss {val:.4f}", flush=True)
        if val < best:
            best, best_state = val, {k: v.clone() for k, v in net.state_dict().items()}
    net.load_state_dict(best_state)
    return net


def _ms_per_forecast(fn, row, repeats=2000):
    fn(row)
    start = time.perf_counter()
    for _ in range(repeats):
        fn(row)
    return 1000 * (time.perf_counter() - start) / repeats


def compare(cfg) -> dict:
    import torch
    from torch import nn

    torch.set_num_threads(8)
    fc, q, seed = cfg.forecast, cfg.policy.predictive.quantile, cfg.seed
    tune_days = [fc.train_days[1], fc.test_days[0]]
    # The 25-feature rows, the same moments as train() keeps.
    x, now, y = forecaster.dataset(cfg, fc.train_days, FEATURES)
    rng = np.random.default_rng(seed)
    keep = np.flatnonzero((now > 0) | (y > 0) | (rng.random(len(y)) < fc.idle_keep_fraction))
    ratio = np.log((y + 1) / (now + 1)).astype(np.float32)
    x_val, now_val, y_val = forecaster.dataset(cfg, tune_days, FEATURES)
    x_test, now_test, y_test = forecaster.dataset(cfg, fc.test_days, FEATURES)
    busy_val = np.flatnonzero((now_val > 0) | (y_val > 0))
    busy = np.flatnonzero((now_test > 0) | (y_test > 0))
    ratio_val = np.log((y_val + 1) / (now_val + 1)).astype(np.float32)

    # Features for the networks: missing values (no requests yet in a window) become 0 after scaling.
    mean, std = np.nanmean(x[keep], axis=0), np.nanstd(x[keep], axis=0) + 1e-6
    scale = lambda a: np.nan_to_num((a - mean) / std).astype(np.float32)   # noqa: E731
    xs, xs_val, xs_test = scale(x), scale(x_val), scale(x_test)
    tensor = torch.from_numpy

    # A network can predict far outside anything seen in training (a tree model cannot): cap every
    # prediction to the training range, so one wild value cannot dominate the score.
    lo, hi = float(ratio[keep].min()), float(ratio[keep].max())

    def to_load(pred_ratio, now_):
        return (now_ + 1) * np.exp(np.clip(pred_ratio, lo, hi)) - 1

    results = {"quantile": q, "test_rows": int(len(busy)), "models": {}}
    record = lambda name, pred, ms, params: results["models"].update(   # noqa: E731
        {name: {**forecaster.score(y_test[busy], pred, q), "ms_per_forecast": ms, "parameters": params}})

    # 0. No model: the load stays as now.
    record("next minute = now", now_test[busy], 0.0, 0)

    # 1. Our gradient-boosted trees, as saved (not refitted).
    model = pickle.loads(forecaster.model_path(cfg, FEATURES, q).read_bytes())["model"]   # our own file
    trees = forecaster.FastTrees(model)
    record("gradient-boosted trees (ours)", to_load(model.predict(x_test[busy]), now_test[busy]),
           _ms_per_forecast(trees.predict_one, x_test[busy[0]]),
           int(sum(len(stage[0].nodes) for stage in model._predictors)))

    # 2-3. Linear and MLP on the same 25 features.
    val_batches = [tensor(xs_val[b]) for b in np.array_split(busy_val, 20)]
    val_targets = [tensor(ratio_val[b]) for b in np.array_split(busy_val, 20)]
    nets = {"linear": nn.Linear(xs.shape[1], 1),
            "MLP (2 x 64)": nn.Sequential(nn.Linear(xs.shape[1], 64), nn.ReLU(), nn.Linear(64, 64), nn.ReLU(), nn.Linear(64, 1))}
    for name, net in nets.items():
        print(f"  training {name} ...", flush=True)
        net = _fit(net, lambda b: (tensor(xs[keep[b]]), tensor(ratio[keep[b]])), len(keep), val_batches, val_targets, q, seed)
        with torch.no_grad():
            pred = net(tensor(xs_test[busy])).squeeze(-1).numpy()
            one = tensor(xs_test[busy[:1]])
            ms = _ms_per_forecast(net, one)
        record(name, to_load(pred, now_test[busy]), ms, sum(p.numel() for p in net.parameters()))

    # 4. LSTM on the raw history.
    print("  building 15-minute histories for the LSTM ...", flush=True)
    sig, _, _ = _sequences(cfg, fc.train_days)
    sig_val, _, _ = _sequences(cfg, tune_days)
    sig_test, _, _ = _sequences(cfg, fc.test_days)

    class LSTM(nn.Module):
        def __init__(self):
            super().__init__()
            self.lstm = nn.LSTM(sig.shape[1], 32, batch_first=True)
            self.out = nn.Linear(32, 1)

        def forward(self, s):
            return self.out(self.lstm(s)[0][:, -1])

    val_rows = rng.choice(busy_val, min(len(busy_val), 20000), replace=False)
    val_batches = [tensor(_windows(sig_val, b)) for b in np.array_split(val_rows, 10)]
    val_targets = [tensor(ratio_val[b]) for b in np.array_split(val_rows, 10)]
    print("  training LSTM ...", flush=True)
    net = _fit(LSTM(), lambda b: (tensor(_windows(sig, keep[b])), tensor(ratio[keep[b]])), len(keep),
               val_batches, val_targets, q, seed)
    with torch.no_grad():
        pred = np.concatenate([net(tensor(_windows(sig_test, b))).squeeze(-1).numpy() for b in np.array_split(busy, 200)])
        ms = _ms_per_forecast(net, tensor(_windows(sig_test, busy[:1])), repeats=500)
    record("LSTM (raw 15-min history)", to_load(pred, now_test[busy]), ms, sum(p.numel() for p in net.parameters()))
    return results


def report(results: dict) -> str:
    lines = [f"Forecast of the next 60 s peak at quantile {results['quantile']:g}, on unseen days 47-60 "
             f"({results['test_rows']:,} busy moments). Lower loss is better; 'high enough' should be near "
             f"{results['quantile']:.0%}.", "",
             "| model | forecast error (pinball) | high enough | ms per forecast |", "|---|---|---|---|"]
    for name, m in results["models"].items():
        lines.append(f"| {name} | {m['pinball']:.3f} | {m['coverage']:.1%} | {m['ms_per_forecast']:.3f} |")
    return "\n".join(lines)


def run(cfg, out_dir) -> None:
    results = compare(cfg)
    (out_dir / "model_comparison.json").write_text(json.dumps(results, indent=2) + "\n")
    table = report(results)
    (out_dir / "model_comparison.md").write_text(table + "\n")
    print("\n" + table)
