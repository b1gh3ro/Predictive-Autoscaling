"""The same controller with a small neural network (MLP) as its forecaster, instead of trees.

Why: on forecast error alone, an MLP tied our trees (model_comparison.py). What matters is cost
at equal speed, so this fits one MLP per quantile on exactly the rows the live-trained trees use
(the inputs the controller really sees, live_training.py) and runs it in the benchmark.

Fitting needs PyTorch (uv sync --extra deep); running does not: the saved weights are plain
arrays and a forecast is three small matrix products in NumPy.
"""

from __future__ import annotations

import pickle

import numpy as np

from autoscaler import forecaster

NAME = "mlp_live"
HIDDEN, EPOCHS, BATCH = 64, 8, 2048


class MlpPredictor:
    """predict_one(row) -> ratio, like FastTrees, from saved MLP weights."""

    def __init__(self, saved: dict):
        self.mean, self.std, self.lo, self.hi = saved["mean"], saved["std"], saved["lo"], saved["hi"]
        self.layers = saved["layers"]                     # [(weight, bias), ...], ReLU between them

    def predict_one(self, row: np.ndarray) -> float:
        h = np.nan_to_num((row - self.mean) / self.std)
        for i, (w, b) in enumerate(self.layers):
            h = h @ w.T + b
            if i < len(self.layers) - 1:
                h = np.maximum(h, 0)
        # A network can answer far outside anything seen in training: keep to the training range.
        return float(np.clip(h[0], self.lo, self.hi))


def train(cfg, overrides: list[str]) -> None:
    import torch
    from torch import nn

    from autoscaler.live_training import recorded_rows

    torch.set_num_threads(8)
    fc = cfg.forecast
    x, now, y = recorded_rows(cfg, overrides, fc.train_days)
    xv, nv, yv = recorded_rows(cfg, overrides, [fc.train_days[1], fc.test_days[0]])    # tuning days: pick the epoch
    rng = np.random.default_rng(cfg.seed)
    keep = (now > 0) | (y > 0) | (rng.random(len(y)) < fc.idle_keep_fraction)
    x, ratio = x[keep], np.log((y[keep] + 1) / (now[keep] + 1)).astype(np.float32)
    busy = (nv > 0) | (yv > 0)
    xv, ratio_v = xv[busy], np.log((yv[busy] + 1) / (nv[busy] + 1)).astype(np.float32)
    mean, std = np.nanmean(x, axis=0), np.nanstd(x, axis=0) + 1e-6
    scale = lambda a: torch.from_numpy(np.nan_to_num((a - mean) / std).astype(np.float32))   # noqa: E731
    xs, xvs, t, tv = scale(x), scale(xv), torch.from_numpy(ratio), torch.from_numpy(ratio_v)
    for q in fc.quantiles:
        torch.manual_seed(cfg.seed)
        net = nn.Sequential(nn.Linear(x.shape[1], HIDDEN), nn.ReLU(), nn.Linear(HIDDEN, HIDDEN), nn.ReLU(), nn.Linear(HIDDEN, 1))
        opt = torch.optim.Adam(net.parameters(), lr=1e-3)
        pinball = lambda p, target, q=q: torch.mean(torch.maximum(q * (target - p), (q - 1) * (target - p)))   # noqa: E731
        best, best_state, order = float("inf"), None, np.random.default_rng(cfg.seed)
        for _ in range(EPOCHS):
            for batch in np.array_split(order.permutation(len(t)), len(t) // BATCH):
                opt.zero_grad()
                pinball(net(xs[batch]).squeeze(-1), t[batch]).backward()
                opt.step()
            with torch.no_grad():
                val = pinball(net(xvs).squeeze(-1), tv).item()
            if val < best:
                best, best_state = val, {k: v.clone() for k, v in net.state_dict().items()}
        net.load_state_dict(best_state)
        linear = [m for m in net if isinstance(m, nn.Linear)]
        saved = {"kind": "mlp", "mean": mean, "std": std, "lo": float(ratio.min()), "hi": float(ratio.max()),
                 "layers": [(m.weight.detach().numpy().copy(), m.bias.detach().numpy().copy()) for m in linear],
                 "fingerprint": forecaster._fingerprint(cfg)}
        path = forecaster.model_path(cfg, NAME, q)
        path.write_bytes(pickle.dumps(saved))
        print(f"  MLP q={q:g}: tuning-days loss {best:.4f} -> {path.name}", flush=True)
