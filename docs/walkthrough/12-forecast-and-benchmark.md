# The load forecaster, the simulated benchmark and its report

This page covers the code that answers "is forecasting worth it?". Read it in
data-flow order: `forecast.py` (fit models that predict the peak load of the
next minute, and use one inside a running controller), `sim/bench.py`
(`pas sim run` and `pas sim benchmark`: simulate every policy on days of the
trace the models never saw), `sim/report.py` (`pas report`: turn the benchmark
into a table of cost at equal SLO attainment, and charts), then three scripts:
one repeats the benchmark for several replica startup times, and two run and
summarize the comparison on the real laptop cluster.

Everything the first four files produce is **simulated** and is labelled so in
its output. Only the two `scripts/stage6/` files touch the real cluster. The
simulator itself (`sim/engine.py`) and the policies (`policies.py`) are
explained on their own page; here it is enough to know that the simulator
plays a trace against simulated replicas under a policy, and that the
predictive policy asks the forecaster of this page "how many requests will be
in the system at the worst moment of the next minute?" once per scrape.

## `src/pas/forecast.py`

**What it's for.** A new replica only helps after it has started (assumed
~50 s on a GPU). A reactive autoscaler such as KEDA orders replicas for the
load it sees now, so in a surge it is one startup time late. This module
predicts the load one startup time ahead, so the predictive controller can
order replicas before they are needed. It has two halves that share one
feature function: `train` fits and scores the models offline on the trace, and
`Forecaster` holds a fitted model plus the recent history inside a running
controller (simulated or real).

Some terms used throughout:

- **Forecast horizon:** how far ahead the forecast looks (`forecast.horizon_s`,
  60 s in the base config: startup time plus the delay of metrics and
  decisions). A longer horizon is harder to predict; a shorter one is useless,
  because capacity ordered now arrives after it.
- **Feature:** one number given to the model as input (for example "requests
  per second over the last 30 s"). **Target:** the number it must predict.
- **Quantile:** the q-quantile of an uncertain value is the level it stays
  at or below with probability q. The 0.5-quantile is the median; a
  0.9-quantile forecast is deliberately high, so that the truth exceeds it only
  one time in ten.

### Lines 1–37: Module docstring: what is forecast, from what, and how

```python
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
```

The docstring is the design in four parts.

- **Why:** a reactive autoscaler is always one startup time behind in a
  surge; forecasting `horizon_s` ahead removes that lag when the forecast is
  right.
- **What:** the target is the *peak* of the ideal concurrency over the next
  horizon. "Ideal concurrency" (`sim.engine.demand_series`) is the number of
  requests that would be in the system if each were served immediately on an
  idle replica. It depends only on the traffic, not on any autoscaler, so it
  can be computed from the trace alone. It is in the same unit as KEDA's
  signal (requests in the system), which lets both policies use the same rule,
  replicas = ceil(load / target per replica), and differ only in which load
  they plug in.
- **From what:** only numbers a controller could really read from the servers'
  `/metrics` pages at each scrape. The request-rate features say how many
  requests arrive; the sequence-length features say how big they are. A burst
  of long prompts with long answers occupies a replica much longer than the
  same number of short requests, which request rate alone cannot see. The
  output length of a request is only known when it finishes, so the model gets
  the mean output length of *recently finished* requests instead.
- **How:** gradient-boosted regression trees. A regression tree is a chain of
  yes/no questions about the features ("is the 30 s request rate above 2.5?")
  that ends in a number. **Gradient boosting** builds many small trees one
  after another, each one fitted to the errors the trees before it still make;
  the prediction is the sum of all trees' outputs. Trained with the
  **pinball loss** (explained at `pinball` below) for a quantile q, the model
  learns the q-quantile of the target rather than its average.

Two points of "HOW" matter for understanding the code. First, q is the
policy's cost/latency knob: a high q orders more replicas and violates the SLO
less. Second, the model predicts a *ratio*, (peak + 1) / (load now + 1), not
the peak. A tree can only output values it has seen in training, so a model of
the raw peak could never predict a load higher than the training data's
highest. "The load will double" is a pattern that holds at any scale. The +1
on both sides avoids dividing by zero when nothing is in the system.

The final paragraph states the rule that keeps training and use consistent:
one data layout (the "grid") and one set of feature formulas for both.

### Lines 39–57: Imports and constants

```python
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
```

- `pickle` saves a fitted model to a file and loads it back. `numpy` does the
  array arithmetic for training, where every feature is a whole column.
- `demand_series` and `service_s` come from the simulator: the forecaster is
  trained on the simulator's definition of how long a request takes alone, so
  the two cannot disagree.
- `VARIANTS` names the two feature sets. `rate` uses only request-rate
  features; `rate_length` adds the sequence-length ones. Fitting both is an
  **ablation**: the difference between them is what the length features add.
- `LONGEST_FIXED_WINDOW_S`: most features use the windows listed in
  `forecast.windows_s`, but a few formulas in `_columns` below have their
  window written into the code (the highest load of the last 30 s and 120 s,
  the mean output length over 60, 300 and 900 s, and others). The longest of
  those is 900 s. `check_windows` below needs that number.
- `COUNTERS` are the four cumulative
  [counters](00-index.md#concepts-explained-once-here-pages-link-back) the
  features are built from: requests arrived, prompt tokens arrived, requests
  completed, tokens generated by completed requests. A counter only ever goes
  up, so "how many in the last 30 s" is the reading now minus the reading 30 s
  ago. The fifth series, `in_system`, is a gauge: a current value that goes up
  and down.
- `DAY_S` is the number of seconds in a day; the config gives training and
  test ranges in days.

### Lines 60–72: `offline_grid`: the history a controller would have recorded

```python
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
```

To train, we need what a controller *would have scraped* at every moment of
the trace. This function computes it directly from the trace, without
simulating anything.

- `times` are the scrape times: 0, 5, 10, ... seconds (the scrape interval is
  `cluster.scrape_interval_s`). The `+ 1e-9` makes `np.arange` include the
  last scrape when the duration is an exact multiple of the step.
- `ends` is when each request would finish if served at once on an idle
  replica: arrival time plus `service_s`.
- `np.searchsorted(sorted_array, times, side="right")` returns, for each scrape
  time, how many entries of the sorted array are less than or equal to it. So
  `arrived` is the requests counter at each scrape (the trace is sorted by
  arrival time), and `finished` is the completed counter. End times are not
  sorted (a short request can overtake a long one), so they are sorted first:
  `by_end` is the order that sorts them.
- `total(values, count)` turns "how many requests" into "the sum of a quantity
  over that many requests": `cumsum` gives running totals, the leading 0
  covers "none yet", and indexing with `count` picks the total at each scrape.
  For generated tokens the values are taken in finish order
  (`output_tokens[by_end]`), because that counter grows when a request ends.
- `in_system` is arrived minus finished: the gauge.

"Had every request been served at once" is a real assumption: in training,
the gauge and the completion counters describe a system that never queues. A
running system that is short of replicas has more requests in the system than
this ideal, and completes them later.

### Lines 75–82: `check_windows`: refuse window settings that training and the controller would read differently

```python
def check_windows(cfg: Config) -> None:
    """The history kept by a running Forecaster is sized by the longest configured window, and
    windows are counted in whole scrapes: refuse settings under which training and the running
    controller would silently compute different features."""
    step, windows = cfg.cluster.scrape_interval_s, cfg.forecast.windows_s
    if any(w % step for w in windows) or max(windows) < LONGEST_FIXED_WINDOW_S:
        raise PasError(f"forecast.windows_s must be multiples of cluster.scrape_interval_s ({step} s) "
                       f"and reach at least {LONGEST_FIXED_WINDOW_S} s")
```

The features are computed in two places: on whole columns when training
(`features`) and on a short stored history while the controller runs
(`Forecaster`). A model is only useful if both places compute the same numbers.
Two settings could break that without any error, so they are refused here.

- **A window that is not a multiple of the scrape interval.** History exists
  only at scrape times, so "the last `w` seconds" is really "the last
  `w // step` scrapes". With a 5 s interval, a 12 s window would count the
  arrivals of 10 s and then divide by 12: a rate that is too low, under a name
  that says 12 s. `w % step` is non-zero for such a window.
- **A longest configured window shorter than 900 s.** A running `Forecaster`
  keeps only as much history as the longest window in `forecast.windows_s`
  needs. The formulas with fixed windows look back up to
  `LONGEST_FIXED_WINDOW_S` (900 s). If the configured windows stopped at
  300 s, the running forecaster would keep 300 s of history, and its "last
  900 s" would quietly cover only 300 s, while training, which has the whole
  trace, would really look back 900 s. The model would then be fed features it
  was not trained on, and its forecasts would be wrong without any sign of it.

`train` and `Forecaster.__init__` both call this, so neither a model fitted
under such settings nor a controller running under them can exist. This is
the "fail loudly" rule again: an error at the start instead of plausible but
wrong numbers.

### Lines 85–105: `_columns`: the feature formulas, written once

```python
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
```

This is the one place that defines the features. It is written against four
small helpers instead of against arrays, so the same code computes a whole
table of rows during training (the helpers work on numpy columns) and one row
inside the running controller (the helpers work on plain numbers). If the
formulas existed twice, the two copies could drift apart, and the model would
be asked about inputs that differ from what it was trained on, with no error
to show it.

The features, in column order:

- The gauge now, and its highest value over the last 30 s and 120 s. A recent
  maximum above the current value says "a burst just passed".
- The arrival rate (requests per second) over each trailing window of
  `forecast.windows_s` (5 s to 900 s in the base config). Short windows react
  fast and are noisy; long ones are smooth and slow. Giving the model both
  lets it see a trend: a 15 s rate far above the 300 s rate is a surge
  starting.
- Only for the `rate_length` variant: prompt tokens per second over the same
  windows; the mean prompt length of arrivals over 30 s and 300 s; the mean
  output length of requests that finished in the last 60, 300 and 900 s; and
  three "offered load" features.
- **Offered load** combines rate and length into the unit of the target. If
  requests arrive at `rate` per second and each takes S seconds alone, then on
  average `rate x S` requests are in the system. Here S is the replica model's
  service time: a fixed prefill cost, plus a cost per prompt token, plus
  `tpot_s` per output token. Multiplying through by the rate gives the three
  terms of the formula. The output length used is always the 300 s mean,
  for all three rate windows.

`divide` returns NaN ("not a number", used here as "unknown") when nothing
finished or arrived in the window, since a mean of no requests does not exist.
The tree model handles NaN natively: each question in a tree also records
which way to go when the value is missing.

Note that some windows here are fixed numbers in the code (30 and 120 for the
recent maximum; 60, 300, 900; 30, 300; 15, 60, 300) and are not read from
`forecast.windows_s`.

### Lines 108–119: `features`: the formulas on whole columns (training)

```python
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
```

The training route. `idx` is an array of grid positions (scrape numbers), and
each helper returns a whole array, one value per position.

- `before(k)` is the position k scrapes earlier, but never below 0. Before the
  history began there is nothing to read, so the earliest reading stands in
  for it. The consequence is that near the start of the data a "900 s" window
  really covers less time, while the rate is still divided by 900.
- `over(key, w)`: the counter now minus the counter `w // step` scrapes ago.
  `//` is integer division, so a window that is not a multiple of the scrape
  interval would be silently shortened; the config asks for multiples.
- `recent_max(w)`: stacks the gauge at 0, 1, ..., `w // step` scrapes ago and
  takes the maximum at each position.
- `np.errstate(...)` silences numpy's warnings for 0/0, which is expected here
  and yields NaN, the "unknown" value described above.
- `np.column_stack` puts the feature columns side by side: one row per moment,
  one column per feature.

### Lines 122–131: `reference` and `peak_ahead`: the load now and the target

```python
def reference(grid: dict[str, np.ndarray], idx: np.ndarray) -> np.ndarray:
    """The load "now" that forecasts are expressed relative to: requests in the system at the last scrape."""
    return grid["in_system"][idx].astype(float)


def peak_ahead(demand: np.ndarray, cfg: Config) -> np.ndarray:
    """For every scrape time t: the highest demand during the `horizon_s` seconds after t (the target)."""
    h, step = cfg.forecast.horizon_s, cfg.cluster.scrape_interval_s
    padded = np.concatenate((demand, np.zeros(h)))
    return np.lib.stride_tricks.sliding_window_view(padded, h).max(axis=1)[::step]
```

- `reference` is the "load now" that the ratio is relative to: the gauge at
  the last scrape. It is a function of its own so that training and scoring
  use the same definition.
- `peak_ahead` computes the target. `demand` has one value per second. For
  each second t it takes the maximum of the next `h` values (seconds t to
  t + h − 1). `sliding_window_view` produces all those overlapping windows
  without copying the data, `.max(axis=1)` takes each window's maximum, and
  `[::step]` keeps only the seconds at which a scrape happens.
- The array is padded with `h` zeros so that the last moments of the data
  still have a full window. Their "future" is partly made of these zeros, so
  the target near the very end of a day range is the peak of whatever data
  remains.

### Lines 134–141: `dataset`: features, load now and target for a range of days

```python
def dataset(cfg: Config, days: tuple[int, int], variant: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(features, load now, true peak ahead) at every scrape of the given days of the trace."""
    workload = load_workload(cfg, days[0] * DAY_S, (days[1] - days[0]) * DAY_S)
    grid = offline_grid(workload, cfg)
    y = peak_ahead(demand_series(workload, cfg.sim.replica), cfg)
    n = min(len(y), len(grid["requests"]))
    idx = np.arange(n)
    return features(grid, idx, cfg, variant), reference(grid, idx), y[:n]
```

It puts the pieces together for the days `[first, last)` of the trace: load
those days as one workload, build the grid, compute the target from the ideal
demand, and return three aligned arrays (row i of each belongs to scrape i).
The grid and the target can differ in length by a sample because they are
built differently, so both are cut to the shorter length `n`.

### Lines 144–153: `model_path` and `_fingerprint`: where a model lives and what it depends on

```python
def model_path(cfg: Config, variant: str, quantile: float) -> Path:
    return REPO_ROOT / cfg.forecast.models_dir / f"h{cfg.forecast.horizon_s}" / f"{variant}-q{quantile:g}.pkl"


def _fingerprint(cfg: Config) -> dict:
    """What the features and the target are computed from: a model is refused if any of it has
    changed since it was fitted. (Not the training days or the tree settings: refitting with
    those changed simply replaces the model.)"""
    return {"horizon_s": cfg.forecast.horizon_s, "windows_s": cfg.forecast.windows_s,
            "scrape_interval_s": cfg.cluster.scrape_interval_s, "replica_model": cfg.sim.replica.model_dump()}
```

- A model file is named after its horizon, variant and quantile, for example
  `data/forecasters/h60/rate_length-q0.9.pkl`. The format code `:g` prints
  0.9 as `0.9`, without trailing zeros.
- The fingerprint is saved inside the file. When a model is loaded later, its
  fingerprint is compared with the current config's, and a mismatch is an
  error. This is the "fail loudly" rule: a model fitted for a 60 s horizon,
  used with a 130 s one, would return plausible numbers that mean something
  else. The fingerprint covers the horizon, the windows, the scrape interval
  and the replica model (which the offered-load features and the target
  depend on): the settings that decide what the model's inputs and its output
  *mean*. It does not cover the training days, the tree settings, the seed or
  the trace settings. Those change how good the model is, not what its numbers
  mean, and a model refitted with them changed is written to the same file
  and replaces the old one. The cost of leaving them out: a model fitted on
  other training days loads without complaint, so after changing such a
  setting it is up to you to run `pas forecast train` again.

### Lines 156–167: `pinball` and `score`: how good is a quantile forecast?

```python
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
```

**The pinball loss.** Let d = truth − forecast. If the forecast was too low
(d > 0) the loss is q × d; if it was too high (d < 0) it is (1 − q) × |d|.
`np.maximum(q * d, (q - 1) * d)` computes exactly that, since one of the two
products is always the non-negative one. For q = 0.9, being 1 request too low
costs 0.9 and being 1 too high costs 0.1: under-forecasting is nine times as
expensive, so a model that minimizes this loss learns to sit high enough to be
too low only about 10% of the time. That value is the 0.9-quantile. For q = 0.5
both sides cost the same and the loss is half the mean absolute error. Because
the loss is lowest for the true quantile, the same function can train the
models and compare them afterwards.

`score` reports four numbers for one set of forecasts:

- `pinball`: the loss above, in requests in the system.
- `coverage`: the share of moments at which the forecast was at or above the
  truth. For a well-calibrated q-quantile model it is close to q. A 0.9 model
  with 70% coverage is not doing what its name says.
- `mean_over`: the average amount by which the forecast was too high. This is
  the capacity that would be paid for and not needed.
- `mean_under`: the average amount by which it was too low. This is load
  nobody provisioned for, which becomes queueing and SLO violations.

### Lines 170–181: `train`: setup

```python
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
```

- scikit-learn is imported inside the function, so commands that never train
  (most of them) do not pay its import time.
- `check_windows(cfg)` stops the fit before any data is loaded if the window
  settings are ones the running controller could not reproduce (see above).
- `report` starts with the settings that define the experiment. It is returned
  to the caller (`pas forecast train` saves it as `report.json` in a results
  folder).

**Train and test split.** The models are fitted on `train_days` (days 0–40 in
the base config) and scored on `test_days` (days 47–61), which they have never
seen. A model flexible enough to fit well can also memorize its training data,
so its error there says little; only the error on held-out data estimates how
it will do on traffic it has not seen. The test days come *after* the training
days because that is how a forecaster is used: fitted on the past, run on the
future. The simulated benchmark below also runs on `test_days`, so no policy is
ever evaluated on traffic its forecaster was fitted to.

### Lines 182–193: `train`: the training rows, the test rows and the reactive baseline

```python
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
```

For each variant:

- `dataset(...)` gives features `x`, load now `ref` and true peak `y` on the
  training days.
- `keep` thins out the idle moments. Most of the night nothing is in the
  system and nothing arrives within the horizon; those rows all say "0 stays
  0" and would dominate the training set. Every row with load now or load
  ahead is kept, and each fully idle row is kept with probability
  `idle_keep_fraction` (10%): `rng.random(n) < 0.1` is true for about a tenth
  of the entries.
- `rng` is a random number generator seeded from the config
  (`experiment.seed`), so the same config gives the same training set and a
  run can be repeated. It is created *inside* the loop, once per variant. Both
  variants therefore start from the same seed and draw the same random
  numbers, and since `ref` and `y` do not depend on the variant, both keep
  exactly the same idle rows. This matters for the ablation: the two variants
  are compared to see what the length features add, and that comparison is
  fair only if the features are the *only* difference. An earlier version
  created `rng` once before the loop, so the second variant drew different
  numbers and was fitted on a different 10% of the idle moments.
- `ratio` is what the model is trained to predict: the logarithm of
  (peak + 1) / (load now + 1). The logarithm makes "doubles" and "halves" equal
  steps in opposite directions (+0.69 and −0.69). Undoing it later with `exp`
  always gives a positive ratio, so the forecast, (load now + 1) × ratio − 1,
  can never fall below −1.
- `xt, ref_t, yt` are the same three arrays on the test days. `busy` selects
  the test moments with load now or ahead; scores are computed only there,
  because forecasting 0 for an empty night is right by default and would make
  every model look good.
- The `if` block runs once (for the first variant; the test days and their
  truth are the same for both). It records the row counts and scores the
  **reactive baseline**: the forecast "the peak ahead equals the load now",
  which is what a reactive autoscaler implicitly assumes. A trained model is
  only worth having if it beats this at the same quantile.

`train_rows` in the report is recorded for the first variant; the second one
keeps the same rows, so the count holds for both.

### Lines 194–208: `train`: fit, score and save one model per quantile

```python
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
```

- `HistGradientBoostingRegressor` is scikit-learn's fast gradient-boosted
  trees ("Hist" because it first sorts each feature's values into bins, a
  histogram, which makes finding good split points cheap). `loss="quantile"`
  with `quantile=q` selects the pinball loss. `max_iter` is the largest
  number of trees, `learning_rate` how much each new tree is allowed to
  correct, and `max_leaf_nodes` the size of each tree; all three come from
  the config.
- **Early stopping.** The model usually ends up with fewer trees than
  `max_iter`. Nothing here asks for that: it is scikit-learn's default for
  training sets of more than 10,000 rows, and this one has far more. It sets
  aside 10% of the training rows, measures the loss on them after each new
  tree, and stops when that loss has not improved for several trees in a row.
  Trees added after that point would fit noise in the other 90%. The 10% are
  taken from the *training* days; the test days stay unseen.
- `random_state` fixes the model's own randomness, which includes which rows
  are set aside, so a refit with the same config gives the same model.
- `.fit(x, ratio)` trains on the kept training rows.
- `predicted` converts the model's output on the test days back into requests
  in the system: undo the logarithm with `exp`, multiply by (load now + 1),
  subtract the 1.
- The model is saved with `pickle` together with the fingerprint.
  `mkdir(parents=True, exist_ok=True)` creates the folder if needed.
- The row for the report holds the variant, the quantile and the four scores
  on the busy test moments; it is also printed, so progress is visible while
  the 14 models (2 variants × 7 quantiles in the base config) are fitted.

### Lines 211–232: `FastTrees`: the fitted trees as flat arrays

```python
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
```

The docstring gives the reason: scikit-learn's `predict` is fast per row only
when given many rows at once. A controller asks for one row per scrape, and a
simulated fortnight has 240,000 scrapes per run, so the fixed cost per call
would dominate. This class re-implements prediction for a single row.

- `model._predictors` is scikit-learn's internal list of boosting stages; each
  holds one tree, whose `.nodes` is a table with one record per node (which
  feature it asks about, the threshold, the numbers of its left and right
  children, whether it is a leaf, and its output value). These are private
  attributes of scikit-learn (the leading underscore), so a scikit-learn
  upgrade may change them; the test that compares this class with
  scikit-learn's own `predict` is what would catch that.
- All trees' node tables are joined into one long table (`np.concatenate`).
  Within each tree, children are numbered from 0, so each tree's numbers are
  shifted by the position where that tree starts in the long table
  (`offsets`). `np.repeat` builds the shift for every node.
- `roots` is where each tree starts; the remaining attributes are plain
  columns of the long table.
- `baseline` is the constant the model adds to the sum of the trees' outputs
  (its starting guess before any tree was built).

### Lines 234–242: `predict_one`: walk every tree one level per step

```python
    def predict_one(self, row: np.ndarray) -> float:
        at = self.roots
        while True:
            inner = ~self.leaf[at]
            if not inner.any():
                return self.baseline + float(self.value[at].sum())
            x = row[self.feature[at]]
            go_left = np.where(np.isnan(x), self.missing_left[at], x <= self.threshold[at])
            at = np.where(inner, np.where(go_left, self.left[at], self.right[at]), at)
```

`at` holds the current node of every tree; it starts at the roots.

- `inner` marks the trees that have not yet reached a leaf. When none is left,
  the prediction is the baseline plus the sum of the leaves' values.
- `x = row[self.feature[at]]` reads, for every tree at once, the feature its
  current node asks about.
- `go_left`: the feature value is at or below the node's threshold; or, if the
  value is NaN, the direction the node recorded for missing values.
- The last line moves every unfinished tree to its left or right child and
  leaves finished trees where they are.

The loop runs as many times as the deepest tree has levels, and each pass is a
few numpy operations over all trees at once, instead of a separate walk per
tree in Python.

### Lines 245–255: `Forecaster`: a model plus the history it needs

```python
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
```

This is the object the predictive policy holds while it runs.

- `check_windows(cfg)` runs first. The next lines size the history by the
  longest *configured* window and count windows in whole scrapes; the check
  refuses the settings under which that would give other features than
  training did (see `check_windows` above).
- `rows` is how many scrapes of history the longest window needs: 900 s at a
  5 s interval is 180 intervals, which needs 181 readings.
- `history` holds one list per counter and one for the gauge: the live
  counterpart of the training grid.
- `last_scrape` and `prediction` implement "once per scrape": a controller may
  ask more often than the metrics change, and asking twice about the same
  scrape must neither add the same reading twice nor cost a second
  prediction.

### Lines 257–268: `Forecaster.load`: read a fitted model, or say what to run

```python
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
```

Three checks, each a `PasError` with the fix in the message: the variant
exists, the model file exists (otherwise: run `pas forecast train`), and the
file's fingerprint matches the current config. Unpickling runs code contained
in the file, so it is only safe for files one wrote oneself; the comment
records that this is such a file. `@classmethod` makes `load` an alternative
constructor: `Forecaster.load(cfg, "rate_length", 0.9)`.

### Lines 270–290: `observe_and_predict`: one new scrape in, one forecast out

```python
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
```

The controller passes an `Observation` whose `extra` carries the scrape's
timestamp, the four counters and the gauge (the simulator and the real
cluster controller both fill these in).

- If this scrape was already seen, the stored prediction is returned.
- Otherwise the new readings are appended, and the oldest are dropped once
  the history is longer than `rows`.
- The feature row is computed with `_columns`, the same formulas as in
  training, but with helpers that work on Python lists: `over` subtracts the
  reading `w // step` scrapes back (or the oldest one held, the same rule as
  `before` in `features`), `recent_max` takes the maximum of the last few
  gauge readings, `divide` returns NaN for a zero denominator.
- `predict_one` returns the model's output, the logarithm of the ratio, and
  the last line turns it into requests in the system exactly as `train` did
  for scoring.

The comment explains why this is plain Python and not numpy: for single
numbers, numpy's per-call overhead is larger than the arithmetic. A test
checks that this route and the training route produce the same row.

## `src/pas/sim/bench.py`

**What it's for.** It runs the simulator: once for the configured policy
(`pas sim run`), or for every policy family across a range of settings
(`pas sim benchmark`). The benchmark is what the comparison between policies
rests on, so its design, curves instead of single points, is the main thing
to understand here.

### Lines 1–11: Module docstring: compare curves, not points

```python
"""`pas sim run` and `pas sim benchmark`: simulate policies on the held-out days of the trace.

The benchmark answers "which policy is better" the only fair way: every
policy has a knob that buys latency with replicas (KEDA's target per replica,
the forecaster's quantile, ...), so each policy family is run across its knob
(`sim.benchmark` in configs/base.yaml) and the families are compared as
CURVES of cost against SLO violations. One policy beats another when its
curve lies below and to the left: fewer replica-hours at the same violations.

All of it is simulated (sim/engine.py); the results folder kind is "sim".
"""
```

Every autoscaling policy has a setting that trades cost for latency: KEDA's
target load per replica, the CPU HPA's target utilization, the forecaster's
quantile. Comparing "KEDA at target 2" with "predictive at q = 0.9" says
nothing, because either could be made to look better by turning its knob. So
each **family** (a policy with a list of knob values) is simulated at every
value, giving a set of (cost, SLO violations) points per family: a curve. A
family is better when its curve is lower and further left, that is, it needs
fewer replica-hours for the same share of violations. All of this is
simulated, and the results folders are of kind `sim`.

### Lines 13–26: Imports

```python
from __future__ import annotations

import itertools
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from pas.config import Config, load_config
from pas.forecast import DAY_S
from pas.plugins import params
from pas.policies import build_policy
from pas.results import RunDir
from pas.sim.engine import SimResult, Simulation
from pas.trace import load_workload
```

`itertools.product` enumerates grid combinations and `ProcessPoolExecutor`
runs simulations in parallel processes (both explained at `benchmark` below).
`params` reads a policy's settings from the config, `build_policy` creates the
policy object, `RunDir` is one results folder (it saves the resolved config),
and `Simulation` is the simulator.

### Lines 29–34: `simulate`: one policy on the held-out days

```python
def simulate(cfg: Config) -> SimResult:
    """The configured policy on forecast.test_days. A static policy starts with its replicas ready."""
    first, last = cfg.forecast.test_days
    workload = load_workload(cfg, first * DAY_S, (last - first) * DAY_S)
    initial = params(cfg, "autoscaler").replicas if cfg.autoscaler.policy == "static" else None
    return Simulation(cfg, build_policy(cfg), workload, initial).run()
```

- The workload is the test days of the trace, the days no forecaster was
  fitted on (see the train/test split above). Every policy is simulated on
  the same days, including the ones that use no forecaster, so all face the
  same traffic.
- A static policy (a fixed number of replicas) starts with all its replicas
  already serving. Otherwise it would begin with the cluster's minimum and
  spend the first startup time short of capacity, which would charge a fixed
  fleet for a scale-up it never does in reality. For the other policies
  `None` lets the simulator start at the minimum.

### Lines 37–44: `_line` and `_timeline_arrays`: one printed line, compact timelines

```python
def _line(label: str, s: dict) -> str:
    return (f"{label:55s} SLO {s['slo_attainment']:7.2%}  p99 TTFT {s['ttft_s']['p99']:6.1f} s  "
            f"{s['replica_hours']:7.1f} replica-h  (mean {s['mean_replicas']:.2f}, peak {s['peak_replicas']})")


def _timeline_arrays(result: SimResult) -> dict[str, np.ndarray]:
    """The replica timeline in compact types (a fortnight at 5 s is 240,000 samples per series)."""
    return {k: v.astype(np.float32 if k == "t" else np.int32) for k, v in result.timeline.items()}
```

- `_line` formats one result: SLO attainment, the 99th percentile of TTFT,
  the cost in replica-hours, and the mean and peak number of replicas. The
  format codes (`:55s`, `:7.2%`) pad the columns so that the lines of a
  benchmark align.
- `_timeline_arrays` shrinks the per-scrape timeline before saving it. numpy
  defaults to 8 bytes per number; here times become 32-bit floats and
  everything else 32-bit integers (`int32`, up to about 2.1 billion), half
  the size. With six series of 240,000 samples per run and dozens of runs,
  this keeps the results folder small. An earlier version used 16-bit
  integers (up to 32,767). That is enough for replica counts, but
  `in_system` is stored the same way, and a number too large for its integer
  type is not refused: it wraps around to a wrong, often negative, value. A
  fleet that is far too small for a fortnight of traffic can collect a
  backlog beyond 32,767 requests, so the type was widened. The files are
  compressed when saved, so the wider type costs little on disk.

### Lines 47–56: `run`: `pas sim run`

```python
def run(cfg: Config) -> RunDir:
    """`pas sim run`: one simulation of the configured policy."""
    out = RunDir(cfg, "sim")
    result = simulate(cfg)
    out.write_json("summary.json", result.summary)
    np.savez_compressed(out.path / "timeline.npz", **_timeline_arrays(result))
    print("SIMULATED (replica speed measured on the laptop; startup time and independent replicas assumed)")
    print(_line(cfg.autoscaler.policy, result.summary))
    print(f"results -> {out.path}")
    return out
```

One simulation: create the results folder, simulate, write the summary as
JSON and the timeline as a compressed numpy file (`.npz`, several named arrays
in one file; `**` passes the dict as name=array arguments). The first printed
line says SIMULATED and names what is measured (replica speed) and what is
assumed (startup time, replicas that do not slow each other down), following
the project rule that simulated results are always labelled.

### Lines 59–64: `_one`: one benchmark point, in a worker process

```python
def _one(job: tuple[list[str], list[str], str, str | None, str, dict]) -> tuple[dict, dict]:
    """One benchmark point, in a worker process: (row for runs.jsonl, timeline arrays)."""
    files, sets, family, role, policy, settings = job
    overrides = [f"autoscaler.policy={policy}"] + [f"autoscaler.params.{policy}.{k}={v}" for k, v in settings.items()]
    result = simulate(load_config(files, [*sets, *overrides]))
    return {"family": family, "role": role, "policy": policy, "settings": settings, **result.summary}, _timeline_arrays(result)
```

A job is everything needed to rebuild the config in another process: the
config files, the user's `--set` overrides, and this point's family name,
role, policy and settings. Policy and settings are turned into overrides such as `autoscaler.policy=keda`
and `autoscaler.params.keda.target_per_replica=2`, appended after the user's
so that the grid value wins. The config is loaded again inside the worker
rather than sent to it, so each point goes through the same validation as a
normal run. The function is at module level, not nested, because a process
pool must be able to find it by name in the worker.

The family's name and `role` take no part in the simulation. They are carried
through the job only to be written into the row, next to the result. `role`
is the family's `role` from `sim.benchmark` (`None` if it has none). Saving it
in every row makes a benchmark folder self-describing: `pas report` can tell
from `runs.jsonl` alone which family to draw as the KEDA baseline, as ours or
as the oracle, without a list of family names anywhere in the code.

### Lines 67–78: `benchmark`: every family across its grid, in parallel

```python
def benchmark(cfg: Config, files: list[str], sets: list[str]) -> RunDir:
    """`pas sim benchmark`: every family of sim.benchmark across its grid, in parallel."""
    out = RunDir(cfg, "sim")
    jobs = [(files, sets, fam.name, fam.role, fam.policy, dict(zip(fam.grid, values, strict=True)))
            for fam in cfg.sim.benchmark for values in itertools.product(*fam.grid.values())]
    print(f"SIMULATED benchmark: {len(jobs)} simulations of trace days {cfg.forecast.test_days} -> {out.path}")
    with ProcessPoolExecutor(cfg.sim.workers) as pool:
        for i, (row, timeline) in enumerate(pool.map(_one, jobs)):
            out.append_jsonl("runs.jsonl", {"run": i, **row})
            np.savez_compressed(out.path / f"timeline_{i:03d}.npz", **timeline)
            print(_line(f"{row['family']}  {row['settings']}", row), flush=True)
    return out
```

- `jobs`: for each family in `sim.benchmark`, `itertools.product` yields every
  combination of its grid's values. A grid `{variant: [rate], quantile: [0.5,
  0.9]}` gives two combinations; `dict(zip(names, values))` turns each back
  into settings such as `{variant: rate, quantile: 0.5}`.
- **Process pool:** Python runs one thread of Python code at a time, so
  CPU-heavy work is parallelized with separate processes. A
  `ProcessPoolExecutor` starts `sim.workers` of them and hands each a job;
  `pool.map` returns the results in the order of the jobs, whichever finishes
  first. The simulations are independent of each other, which makes this safe.
- Each result is appended to `runs.jsonl` (one JSON object per line) with its
  run number, and its timeline is saved as `timeline_000.npz`, `_001`, ...
  Writing as results arrive means an interrupted benchmark keeps what it
  finished. `flush=True` makes each line appear immediately even when the
  output is redirected to a file.

## `src/pas/sim/report.py`

**What it's for.** `pas report` reads a benchmark folder and produces the
comparison: a table of the replica-hours each policy family needs to reach
the same SLO attainment, and up to four charts. Nothing here simulates; it
only reads `runs.jsonl`, the timelines and (optionally) the forecasters'
report.

### Lines 1–14: Module docstring: cost at equal SLO attainment

```python
"""`pas report`: tables and charts from a simulated benchmark (and the forecasters' scores).

The comparison that matters is cost AT EQUAL SLO ATTAINMENT. Each policy
family's benchmark points are reduced to its frontier (the points no other
point of the family beats on both cost and attainment), and the frontier is
read off at fixed attainment levels by straight-line interpolation. A family
whose frontier does not reach a level gets no number there, rather than an
extrapolated one.

Charts are PNGs in the project's validated palette (analysis.SERIES, four
colors). A policy keeps its color in every chart (COLORS, by role), so the
orange line is always our controller; the oracle, a bound and not a policy one
could run, is drawn in ink.
"""
```

Two policies can only be compared on cost if they deliver the same quality.
So for each family the code (1) keeps only its **frontier**, the points not
beaten by another point of the same family, and (2) reads off the cost at
fixed attainment levels (97%, 98%, 99%) by drawing straight lines between
neighbouring frontier points. If a family's frontier does not reach a level,
the table has no number there: guessing beyond the measured points
(extrapolation) would invent a result. The second paragraph records the chart
conventions: a four-color palette, a fixed color per policy in every chart
(a reader who learned which line is our controller in one chart can rely on
it in the next), and the oracle in ink because it is a bound (it knows the
future), not a policy anyone could deploy.

### Lines 16–30: Imports and constants

```python
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from pas.analysis import GRID, INK, INK_2, SERIES, SURFACE, _style
from pas.util import PasError

LEVELS = (0.97, 0.98, 0.99)   # SLO attainment levels at which costs are compared
# Role of a benchmark family (sim.benchmark[].role) -> its color, the same in every chart.
# ewma and ours_rate share a color: no chart shows both.
COLORS = {"keda": SERIES[0], "ours": SERIES[1], "ewma": SERIES[2], "cpu": SERIES[3], "ours_rate": SERIES[2],
          "oracle": INK}
```

The colors and the shared axis styling come from `analysis.py`, so the
simulated charts look like the measured ones. `LEVELS` are the attainment
levels of the table, defined once (the startup script below reads them too).

`COLORS` assigns a color to each *role* a family can play in a chart: `keda`,
`ours`, `ewma`, `cpu`, `ours_rate` and `oracle`. A role is not a family name.
Which family has which role is written in `configs/base.yaml` (the `role`
field of an entry of `sim.benchmark`), and the benchmark saves it in every
row of `runs.jsonl`. This module therefore contains no family name at all:
the charts ask for "the family with role `keda`", and a family can be renamed
in the config without touching this file. The keys of `COLORS` are also the
complete list of roles the charts know.

- The oracle has a role like the others (it used to be found by its family
  name, a special case). Its color is ink, not a palette color, because it is
  a bound and not a policy one could run.
- `ewma` and `ours_rate` share the third palette color. The palette has four
  colors, and no chart shows both of these roles.

### Lines 33–46: `load_runs` and `frontier`

```python
def load_runs(path: Path) -> list[dict]:
    if not (path / "runs.jsonl").exists():
        raise PasError(f"{path} is not a benchmark results folder (no runs.jsonl)")
    return [json.loads(line) for line in (path / "runs.jsonl").read_text().splitlines()]


def frontier(rows: list[dict]) -> list[dict]:
    """The rows not beaten on both counts by another row, cheapest first (attainment rises along it)."""
    best, out = -1.0, []
    for r in sorted(rows, key=lambda r: (r["replica_hours"], -r["slo_attainment"])):
        if r["slo_attainment"] > best:
            best = r["slo_attainment"]
            out.append(r)
    return out
```

- `load_runs` reads `runs.jsonl` into a list of dicts and fails with a clear
  message when the folder is not a benchmark folder.
- **Pareto frontier.** Each run is a point (cost, attainment). Point A
  *dominates* point B if A is at least as cheap and attains at least as much,
  and is better on one of the two. A dominated point is a setting nobody
  should pick. The frontier is what remains: along it, more attainment always
  costs more. `frontier` finds it in one pass: sort by cost (and, among equal
  costs, best attainment first), then keep a point only if its attainment is
  higher than everything cheaper. `best` tracks the highest attainment so far.

### Lines 49–58: `cost_at`: read the frontier at one attainment level

```python
def cost_at(front: list[dict], level: float) -> float | None:
    """Replica-hours the frontier needs for `level` attainment: interpolated between its points,
    its cheapest point's cost if that already attains the level, None if it never gets there."""
    if front and level <= front[0]["slo_attainment"]:
        return front[0]["replica_hours"]      # its cheapest point already attains the level
    for a, b in zip(front, front[1:], strict=False):
        if a["slo_attainment"] <= level <= b["slo_attainment"]:
            share = (level - a["slo_attainment"]) / (b["slo_attainment"] - a["slo_attainment"])
            return a["replica_hours"] + share * (b["replica_hours"] - a["replica_hours"])
    return None
```

**Interpolation** is estimating a value between two known points by assuming
a straight line between them. `zip(front, front[1:])` walks the neighbouring
pairs of the frontier. For the pair whose attainments enclose `level`, `share`
says how far `level` lies between the two (0 at `a`, 1 at `b`), and the cost
is taken the same share of the way from `a`'s cost to `b`'s. Attainment rises
strictly along a frontier, so the division is never by zero.

The docstring names the three possible answers; the code handles them in a
different order. The first two lines handle a level at or below the frontier's cheapest
point: that point already attains the level, and nothing on the frontier is
cheaper, so its cost is the answer. Without them such a family would get no
number although it more than reaches the level.

`None` is returned when the level is above the frontier's best point: the
family never gets there, and no cost is invented for it.

### Lines 61–71: `families` and `equal_slo_table`

```python
def families(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["family"], []).append(r)
    return out


def equal_slo_table(rows: list[dict]) -> dict[str, dict[str, float | None]]:
    """family -> {attainment level -> replica-hours needed}."""
    return {name: {f"{level:.0%}": cost_at(frontier(fam), level) for level in LEVELS}
            for name, fam in families(rows).items()}
```

`families` groups the runs by family name (`setdefault` creates the list the
first time a name appears). `equal_slo_table` applies frontier and
interpolation to each family at each level; the keys are formatted levels
such as `"97%"`, so the table can be saved as JSON as it is.

### Lines 74–83: `markdown`: the table as text

```python
def markdown(rows: list[dict]) -> str:
    table = equal_slo_table(rows)
    lines = ["| policy family | " + " | ".join(f"replica-h at {level:.0%} SLO" for level in LEVELS) + " | best point |",
             "|---|" + "---|" * (len(LEVELS) + 1)]
    for name, costs in table.items():
        top = max(families(rows)[name], key=lambda r: r["slo_attainment"])
        cells = [f"{c:.0f}" if c is not None else "not reached" for c in costs.values()]
        lines.append(f"| {name} | " + " | ".join(cells)
                     + f" | {top['slo_attainment']:.2%} at {top['replica_hours']:.0f} h |")
    return "\n".join(lines)
```

It builds a Markdown table: one row per family, one column per level, and a
last column with the family's highest-attainment point. That last column
gives context to a "not reached" cell: it shows how far the family got and at
what cost. Costs are printed as whole replica-hours.

### Lines 86–100: Chart helpers

```python
# ---------------------------------------------------------------- charts

def _plt():
    import matplotlib

    matplotlib.use("Agg")   # draw to files, no window
    import matplotlib.pyplot as plt
    return plt


def _save(plt, fig, path: Path) -> Path:
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path
```

- `_plt` imports matplotlib only when a chart is drawn and selects the `Agg`
  backend, which renders to image files without needing a display. The
  backend must be chosen before `pyplot` is imported, hence the order.
- `_save` writes the figure as a PNG and closes it; an unclosed figure stays
  in memory.

### Lines 103–105: `by_role`: which family plays which role

```python
def by_role(rows: list[dict]) -> dict[str, str]:
    """role -> family name, for the families the benchmark gave a role."""
    return {r["role"]: r["family"] for r in rows if r.get("role")}
```

Every row of `runs.jsonl` carries its family's name and role. This turns the
rows into a lookup table, for example `{"keda": "KEDA (300 s scale-down
window)", "ours": "predictive (rate + length)", ...}`. All rows of a family
give the same pair, so writing it once per row does no harm. `r.get("role")`
skips rows whose role is `None` (a family without a role) and rows with no
`role` field at all, as in benchmark folders written before roles existed;
for such a folder the result is empty. If the config gave two families the
same role, the later one would silently replace the earlier one here.

### Lines 108–128: `frontier_chart`: cost against SLO violations

```python
def frontier_chart(rows: list[dict], roles: list[str], title: str, path: Path) -> Path:
    """Cost against SLO violations: the frontier of each family with one of `roles` (and the oracle's)."""
    plt = _plt()
    fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
    fams, names = families(rows), by_role(rows)
    for role in [*roles, "oracle"]:
        if role not in names:
            continue            # this benchmark has no such family
        name, color = names[role], COLORS[role]
        front = frontier(fams[name])
        x = [100 * (1 - r["slo_attainment"]) for r in front]
        y = [r["replica_hours"] for r in front]
        ax.plot(x, y, color=color, linewidth=2, marker="o", markersize=6, markeredgecolor=SURFACE,
                linestyle="--" if role == "oracle" else "-",
                label=name + (" (perfect forecast: a bound)" if role == "oracle" else ""))
    ax.set_xscale("log")
    ax.set_xlim(0.08, 8)
    ax.set_xticks([0.1, 0.3, 1, 3], ["0.1", "0.3", "1", "3"])
    ax.legend(frameon=False, labelcolor=INK, fontsize=9)
    _style(ax, title, "requests violating the SLO (%, log scale; left is better)", "cost (replica-hours; lower is better)")
    return _save(plt, fig, path)
```

One line per family: its frontier, with the share of violating requests
(100 × (1 − attainment)) on the x axis and replica-hours on the y axis. Lower
left is better.

- The caller passes `roles`, the roles to draw, in legend order. The loop
  goes through those and then `oracle`, which is added to every frontier
  chart. For each role it looks up the family's name (`names[role]`, used as
  the legend label) and the role's color (`COLORS[role]`), so the caller
  passes no colors and a role cannot end up with two colors in two charts.
- A role that no family of this benchmark has is skipped (`continue`). A
  reduced benchmark, for example one without the CPU baseline, still gets
  its chart, with the lines it has.
- The oracle's line is dashed and its label says it is a bound.
- The x axis is logarithmic, because the interesting differences are between
  0.1%, 1% and 3% of violations, which a linear axis would squeeze into a
  corner. A log axis cannot show 0, and the limits are fixed to 0.08%–8%, so a
  point with no violations at all, or with more than 8%, is not visible.
- `_style` applies the shared title, labels and grid.

### Lines 131–136: `nearest`: pick a run to show

```python
def nearest(rows: list[dict], role: str, level: float) -> dict:
    """The frontier point closest to `level` attainment, of the family with this role."""
    names = by_role(rows)
    if role not in names:
        raise PasError(f"the benchmark has no family with role {role!r} (roles: {', '.join(names) or 'none'})")
    return min(frontier(families(rows)[names[role]]), key=lambda r: abs(r["slo_attainment"] - level))
```

The frontier point, of the family with a given role, whose attainment is
closest to a level. The timeline chart uses it to compare runs of similar
quality.

Unlike `frontier_chart`, a missing role is an error here, not something to
skip: the caller asked for one specific run, and there is no run to return.
The error is a `PasError` whose message lists the roles the benchmark does
have ("none" for a folder written before roles existed, which has to be
benchmarked again to be reported). Before, a missing family name surfaced as
a bare `KeyError`.

### Lines 139–159: `timeline_chart`: replicas held around the largest surge

```python
def timeline_chart(bench: Path, picks: list[dict], path: Path, minutes: float = 40) -> Path:
    """Replicas held (starting + serving + draining) around the largest surge of the test days,
    one line per picked benchmark row (colored by its role)."""
    plt = _plt()
    series = [(row["family"], COLORS.get(row.get("role"), INK_2), np.load(bench / f"timeline_{row['run']:03d}.npz"))
              for row in picks]
    t = series[0][2]["t"]
    load = series[0][2]["in_system"].astype(float)
    k = int(60 / (t[1] - t[0]))                                   # one-minute smoothing: find a surge, not a blip
    peak = t[np.argmax(np.convolve(load, np.ones(k) / k, mode="same"))]
    lo, hi = peak - 60 * minutes * 0.4, peak + 60 * minutes * 0.6
    fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
    for label, color, z in series:
        keep = (z["t"] >= lo) & (z["t"] <= hi)
        held = (z["starting"] + z["ready"] + z["draining"])[keep]
        ax.step((z["t"][keep] - lo) / 60, held, where="post", color=color, linewidth=2,
                linestyle="--" if color == INK else "-", label=label)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9, loc="upper left")
    _style(ax, "Replicas held around the largest surge of the test days (simulated)",
           "minutes", "replicas (starting + serving + draining)")
    return _save(plt, fig, path)
```

It shows *how* the policies differ, on the most demanding stretch of the test
days.

- Each pick is one benchmark row (a dict from `runs.jsonl`, such as `nearest`
  returns). The row holds everything the chart needs: the family name becomes
  the label, the role gives the color, and the run number names the timeline
  file to load. A row without a role, or with a role `COLORS` does not know,
  is drawn in the secondary ink color (`COLORS.get(..., INK_2)`) and is not an
  error.
- The surge is located on the first pick's `in_system` series, smoothed with
  a one-minute moving average (`np.convolve` with `k` equal weights) so that
  a single spike does not win over a sustained surge. `np.argmax` gives the
  position of the highest smoothed value.
- The window is 40 minutes: 40% before the peak and 60% after, to show both
  the scale-up and the scale-down.
- For each run it draws replicas *held*: starting + serving + draining, the
  ones that cost money. `ax.step(..., where="post")` draws a staircase, which
  is the honest shape for a count that changes at instants. A series whose
  color is ink is drawn dashed; that is the oracle, the only role with that
  color.

### Lines 162–179: `forecast_chart`: held-out forecast error per quantile

```python
def forecast_chart(report: dict, path: Path) -> Path:
    """Held-out forecast error (pinball loss) per quantile: assuming no change vs the two feature sets."""
    plt = _plt()
    quantiles = [f"{m['quantile']:g}" for m in report["models"] if m["variant"] == "rate"]
    groups = [("load stays as now (reactive)", [report["reactive"][q]["pinball"] for q in quantiles]),
              ("forecast: request-rate features", [m["pinball"] for m in report["models"] if m["variant"] == "rate"]),
              ("forecast: + sequence-length features",
               [m["pinball"] for m in report["models"] if m["variant"] == "rate_length"])]
    fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
    x, width = np.arange(len(quantiles)), 0.26
    for i, ((label, values), color) in enumerate(zip(groups, [GRID, COLORS["ours_rate"], COLORS["ours"]], strict=True)):
        ax.bar(x + (i - 1) * width, values, width - 0.03, color=color, label=label,
               edgecolor=INK_2 if color == GRID else SURFACE, linewidth=0.6)
    ax.set_xticks(x, quantiles)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9)
    _style(ax, "Forecast error on the held-out days (lower is better)", "forecast quantile",
           "pinball loss (requests in system)")
    return _save(plt, fig, path)
```

A grouped bar chart from the forecasters' `report.json`: for each quantile,
the pinball loss of the reactive assumption (grey), of the rate-only models
and of the rate + length models, the last two in their `COLORS`. Lower is
better. Each group of three bars is centered on its quantile
(`x + (i - 1) * width`). The quantile labels are formatted with `:g`, the same
way `train` formats the keys of the reactive scores, so the lookups match.

### Lines 182–199: `report`: `pas report`

```python
def report(bench: Path, forecast: Path | None) -> None:
    """`pas report`: print the equal-SLO table; write it and the charts into the benchmark folder."""
    rows = load_runs(bench)
    md = markdown(rows)
    print("SIMULATED. Replica-hours needed for the same SLO attainment, per policy family:\n\n" + md)
    (bench / "equal_slo.md").write_text(md + "\n")
    (bench / "equal_slo.json").write_text(json.dumps(equal_slo_table(rows), indent=2) + "\n")
    paths = [
        frontier_chart(rows, ["keda", "cpu", "ewma", "ours"],
                       "Cost against SLO violations on the held-out days (simulated)", bench / "frontier.png"),
        frontier_chart(rows, ["ours_rate", "ours"],
                       "What the sequence-length features add (simulated)", bench / "ablation.png"),
        timeline_chart(bench, [nearest(rows, "keda", 0.98), nearest(rows, "ours", 0.98),
                               nearest(rows, "oracle", 0.999)], bench / "timeline.png"),
    ]
    if forecast:
        paths.append(forecast_chart(json.loads((forecast / "report.json").read_text()), bench / "forecast.png"))
    print("\n" + "\n".join(f"chart -> {p}" for p in paths))
```

- Prints the table under a SIMULATED heading and saves it as `equal_slo.md`
  and `equal_slo.json` in the benchmark folder.
- Draws `frontier.png` (KEDA, CPU HPA, EWMA-UCB and ours, plus the oracle),
  `ablation.png` (ours with and without the sequence-length features),
  `timeline.png` (KEDA and ours at their points nearest 98% attainment, and
  the oracle near 99.9%), and, if a forecast folder was given,
  `forecast.png`.
- The charts are described by roles only. Which family has which role comes
  from the rows (`by_role`), which got it from `sim.benchmark` in
  `configs/base.yaml`; the function no longer takes a `names` argument, and
  `cli.py` no longer keeps a second list of family names that had to match
  the config.
- The table needs no roles: it lists every family, with or without one.
- The frontier charts skip a role the benchmark lacks, but the timeline
  chart needs `keda`, `ours` and `oracle`: if one is missing, `nearest`
  raises a `PasError`. By then the table has been printed and saved, and
  only the charts are lost.
- The first chart's title says "on the held-out days" without a number of
  days, so it stays true when `forecast.test_days` is changed.

## `scripts/sim/startup_sensitivity.py`

**What it's for.** The benefit of forecasting should grow with replica
startup time: a reactive autoscaler is late by one startup time, so slow
starts hurt it more. This script checks that in the simulator, for startup
times of 10, 50 and 120 s. It is simulated from start to finish and says so.

### Lines 1–10: docstring

```python
"""SIMULATED: how much does forecasting save as replica startup gets slower?

A forecast is worth the startup time it buys back: with replicas that start in
seconds a reactive autoscaler is barely late, with minutes it is very late. For
each startup time this fits forecasters for a horizon of startup + 10 s (the
metric and decision delay) and benchmarks KEDA, the predictive controller and
the oracle on the held-out days, then prints the cost at equal SLO attainment.

Usage:  uv run python scripts/sim/startup_sensitivity.py     (about 15 minutes)
"""
```

The horizon is tied to the startup time (startup + 10 s for the metric and
decision delay), so each startup time needs its own forecasters.

### Lines 12–19: imports and the startup times

```python
import json

from pas import forecast
from pas.config import REPO_ROOT, load_config
from pas.sim import bench
from pas.sim.report import LEVELS, equal_slo_table, load_runs

STARTUP_S = [10, 50, 120]
```

`STARTUP_S` are the startup times compared. Everything else the script
does now happens inside two functions, `main` and `one_startup`; the last
chunk explains why that matters here.

### Lines 22–29: `main`: the three families, one benchmark per startup time

```python
def main() -> None:
    families = ("[{name: KEDA, policy: keda, grid: {target_per_replica: [0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3]}}, "
                "{name: predictive, policy: predictive, grid: {variant: [rate_length], "
                f"quantile: {load_config().forecast.quantiles}}}}}, "
                "{name: oracle, policy: oracle, grid: {target_per_replica: [1.5, 2, 3, 4]}}]")
    rows = []
    for startup in STARTUP_S:
        rows.append(one_startup(startup, families))
```

- `families` replaces `sim.benchmark` with three families: KEDA, the
  predictive controller with the length features, and the oracle. The value
  is a string in YAML's inline syntax because config overrides are passed as
  `key=value` strings. Only the third piece is an f-string; in it, `}}` is a
  literal closing brace, so `}}}}` closes the grid and the family.
- The predictive family's quantiles are read from the config
  (`load_config().forecast.quantiles`), where the script used to carry its
  own copy of the list. The grid may only name quantiles that
  `forecast.train` fits, and those are exactly `forecast.quantiles`; a copy
  could drift from it, and `validate_plugins` now refuses a quantile without
  a model. Python prints the list as `[0.5, 0.7, ...]`, which is also valid
  YAML.
- None of the three families has a `role`. Roles are for the charts of
  `pas report`; this script only uses the table (`equal_slo_table`), which
  goes by family name.
- The loop runs one reduced benchmark per startup time and collects one row
  of equal-SLO costs from each.

### Lines 30–41: `main`, continued: print and save

```python
    print("\nSIMULATED. Replica-hours at equal SLO attainment, by replica startup time:")
    for level in (f"{x:.0%}" for x in LEVELS):
        for r in rows:
            keda, ours, oracle = (r[k][level] for k in ("KEDA", "predictive", "oracle"))
            saving = f"{1 - ours / keda:.0%} fewer" if keda and ours else "n/a"
            fmt = lambda v: f"{v:.0f}" if v else "not reached"   # noqa: E731
            print(f"  {level} SLO, startup {r['startup_s']:>3} s: KEDA {fmt(keda)}, predictive {fmt(ours)} "
                  f"({saving}), oracle {fmt(oracle)}")
    out = REPO_ROOT / "docs" / "figures" / "sim" / "startup_sensitivity.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2) + "\n")
    print(f"saved -> {out}")
```

For each attainment level and startup time it prints the replica-hours of
KEDA, the predictive controller and the oracle, and the saving of predictive
over KEDA as a percentage (`1 - ours / keda`). Where either did not reach the
level there is no saving to compute ("n/a"). The rows are saved as JSON under
`docs/figures/sim/`; the full results of each benchmark are in its own
results folder.

### Lines 44–53: `one_startup`: fit and benchmark for one startup time

```python
def one_startup(startup: int, families: str) -> dict:
    """Fit the forecasters for this startup time, run the reduced benchmark, return its equal-SLO costs."""
    sets = [f"experiment.name=startup{startup}", f"sim.replica.startup_s={startup}",
            f"sim.replica.startup_jitter_s={startup / 10}", f"forecast.horizon_s={startup + 10}",
            f"sim.benchmark={families}"]
    cfg = load_config(sets=sets)
    print(f"\n=== startup {startup} s: fitting forecasters (horizon {cfg.forecast.horizon_s} s) ===", flush=True)
    forecast.train(cfg)
    table = equal_slo_table(load_runs(bench.benchmark(cfg, [], sets).path))
    return {"startup_s": startup, **table}
```

The overrides set the experiment name, the simulated replica's startup time
and its jitter (a tenth of it), the forecast horizon and the benchmark
families. Then:

- `forecast.train(cfg)` fits the forecasters for this horizon. They are saved
  under `h<horizon>/`, so the three horizons do not overwrite each other. It
  fits both variants, although the benchmark here uses only `rate_length`; the
  returned score report is not kept.
- `bench.benchmark(cfg, [], sets)` runs the families with the same overrides
  (the worker processes rebuild the config from them), and
  `equal_slo_table(load_runs(...))` reduces the result to cost at equal
  attainment, the same reduction as `pas report`.
- The returned dict is the startup time plus one entry per family, each
  mapping a level such as `"98%"` to replica-hours (or `None`).

### Lines 56–58: the `__main__` guard

```python
# The guard matters: the benchmark starts worker processes, which may import this file again.
if __name__ == "__main__":
    main()
```

`__name__` is `"__main__"` only in the process where this file was started
as a script. When a file is merely imported, its top-level code still runs,
but `__name__` is then the module's name and the guard is false.

That matters because `bench.benchmark` uses a process pool. Depending on how
the operating system starts worker processes, a worker may begin as a fresh
Python that imports the main script again to find the code it needs. In the
earlier version of this script all the work stood at the top level of the
file, so such a worker would have started the whole experiment again:
fitting forecasters and opening a pool of its own. With the work inside
`main()` behind the guard, importing the file only defines two functions.

## `scripts/stage6/compare_real.py`

**What it's for.** It runs the predictive controller and KEDA on the real
kind cluster, against the real model server, on the same trace window. The
docstring is explicit about what this shows: that the controller works end to
end on Kubernetes. It does not measure savings, because the laptop's replicas
share one CPU.

### Lines 1–32: docstring

```python
"""Real cluster: the predictive controller against KEDA on the same trace window, in one session.

What this can and cannot show. It runs our controller on real Kubernetes
against a real model server, so it validates the machinery end to end. It
cannot show GPU-like savings: laptop replicas share one CPU, so 4 replicas
deliver about 2.1x one replica's throughput at 2 threads each (1.3x at 4;
NOTES.md). The numbers are therefore "machinery only"; the quantitative
comparison is the simulated benchmark (`pas sim benchmark`).

Settings that differ from configs/base.yaml (SETS), and why:
  2 threads per replica      replicas then add some capacity (see above)
  emulated 50 s startup      the GPU-like startup the forecaster's horizon assumes
  20% of the trace's rate    a load one replica cannot carry but four can (35% and 40% overloaded
                             even four: two calibration runs, NOTES.md)
  prompts capped at 512,     shorter requests, so the window still holds ~120 of them at that load
  outputs at 256             (a 2048-token prompt alone takes ~17 s to prefill at 2 threads)
  TPOT limit 150 ms          the 100 ms limit was set for 4-thread replicas

The forecaster is the one fitted for the simulated benchmark (full trace rate,
4-thread replica speed), used unchanged: its load features are therefore off
for these slower replicas, one more reason the numbers are machinery only.

Cost is counted the same way for both: every pod-second from the first request
until `tail_s` (360 s for both policies) after the last one ended, so replicas
an autoscaler keeps after the traffic count against it.

Order keda, predictive, predictive, keda ("ABBA"), each with a session check,
so a drift of the machine cannot pass for a difference between policies.
About 2 hours, plugged in, nothing else running.

Usage (cluster up):  uv run python scripts/stage6/compare_real.py
"""
```

- The first paragraph is the honest scope: "machinery only". Adding laptop
  replicas adds little capacity, so cost and attainment numbers from here do
  not transfer to GPUs; the simulated benchmark is the quantitative result.
- The settings table lists every departure from the base config with its
  reason. They make the laptop resemble the situation the forecaster is built
  for: replicas that add some capacity, a 50 s startup, and a load that needs
  more than one replica.
- **The forecaster is not refitted for these settings.** It was trained on
  the full trace rate and on the speed of a 4-thread replica; here the rate
  is 20% of that and replicas have 2 threads. Some of its features turn
  arrivals into expected load using the replica's speed, so on these slower
  replicas they understate the load. The docstring states this instead of
  hiding it: a forecaster used outside the conditions it was fitted for is
  one more reason not to read savings out of these runs.
- **Cost.** Both policies are charged for every pod-second from the first
  request until `tail_s` after the last one ended, and `tail_s` is 360 s for
  both (`configs/base.yaml`). KEDA's HPA holds its replicas for 300 s after
  the load drops; our controller's window is 60 s. With a cost clock that
  stopped at the last request, that difference would be invisible in a short
  replay (`replay.py`, page 7).
- **ABBA order.** The laptop's speed drifts over time. If all KEDA runs came
  first, a machine that slowed down would make the second policy look worse.
  Running A, B, B, A gives both policies the same average position in time, so
  a steady drift cancels out. Each run also records a
  [session check](00-index.md#concepts-explained-once-here-pages-link-back).

### Lines 34–41: imports and settings

```python
from pas.config import load_config
from pas.deploy.ops import measurement_session
from pas.replay import replay

SETS = ["experiment.name=stage6", "backend.params.threads=2", "hardware.cpus_per_replica=2",
        "cluster.emulated_startup_delay_s=50", "trace.rate_scale=0.2", "trace.max_input_tokens=512",
        "trace.max_output_tokens=256", "slo.tpot_ms=150"]
ORDER = ["keda", "predictive", "predictive", "keda"]
```

`SETS` are the overrides from the docstring's table, as `key=value` strings;
`ORDER` is the ABBA sequence. The experiment name `stage6` ends up in the
results folders' names, which is how the summary script's usage line finds
them.

### Lines 43–46: four replays in one session

```python
with measurement_session():
    for i, policy in enumerate(ORDER, 1):
        print(f"\n=== [{i}/{len(ORDER)}] replay under policy {policy} ===")
        replay(load_config(sets=[*SETS, f"autoscaler.policy={policy}"]), "cluster", check=True)
```

`measurement_session()` wraps everything that changes the cluster and
restores it afterwards (the project rule for such scripts). Inside, each
iteration loads the config with the common overrides plus the policy, and
calls `replay` against the cluster with `check=True`, which first re-measures
the profile's reference point and saves it with the run.

## `scripts/stage6/summarize_real.py`

**What it's for.** It turns the results folders of `compare_real.py` into a
table (`summary.md`), the same numbers as JSON (`runs.json`) and one chart of
pods held over time (`replicas.png`), all under `docs/figures/real/`.

### Lines 1–5: docstring

```python
"""Table and chart for the real-cluster comparison (scripts/stage6/compare_real.py).

Usage:  uv run python scripts/stage6/summarize_real.py results/*_replay_stage6
Writes docs/figures/real/: runs.json, summary.md and replicas.png (pods held over time, first run of each policy).
"""
```

The folders are given on the command line; the shell expands
`results/*_replay_stage6` in name order, which is time order because folder
names start with a timestamp.

### Lines 7–17: imports

```python
import json
import sys
from pathlib import Path

import yaml

from pas.analysis import INK, INK_2, SURFACE, _style
from pas.config import REPO_ROOT
from pas.sim.report import COLORS

ROLE = {"keda": "keda", "predictive": "ours", "ewma_ucb": "ewma", "hpa_cpu": "cpu"}   # policy -> chart role (its color)
```

`yaml` reads each run's saved config; `sys` gives the command-line arguments.
The script no longer imports the latency helpers: every number it reports is
already in the run's `summary.json`.

### Lines 19–33: read each run

```python
if len(sys.argv) < 2:
    sys.exit(__doc__)
out = REPO_ROOT / "docs" / "figures" / "real"
out.mkdir(parents=True, exist_ok=True)
runs = []
for path in map(Path, sys.argv[1:]):
    s = json.loads((path / "summary.json").read_text())
    session = json.loads((path / "session_check.json").read_text()) if (path / "session_check.json").exists() else {}
    runs.append({
        "run": path.name, "policy": yaml.safe_load((path / "config.yaml").read_text())["autoscaler"]["policy"],
        "requests": s["requests"], "ok": s["ok"], "slo_attainment": s["slo_attainment"],
        "ttft_p50_s": s["ttft_incl_failures_s"]["p50"], "ttft_p95_s": s["ttft_incl_failures_s"]["p95"],
        "ttft_p99_s": s["ttft_incl_failures_s"]["p99"],
        "replica_seconds": s["replica_seconds"], "mean_replicas": s["mean_replicas"],
        "machine_ratio": session.get("ratio"), "path": path})
```

- Called without any folder, the script prints its own docstring (the usage
  text) and stops: `sys.exit` with a string prints it and exits with an error
  status. Before, it wrote an empty table and then failed while drawing the
  chart.
- For each folder it reads the summary and, if present, the session check.
  The policy is read from the run's saved `config.yaml`, not guessed from
  the order.
- Each run becomes one dict with its request counts, SLO attainment, TTFT
  percentiles including failures (p50, p95 and p99, all three from the saved
  summary's `ttft_incl_failures_s`; the p99 used to be recomputed from the
  per-request records, which gave the same number with more code), cost in
  replica-seconds, mean replicas and the machine's speed relative to the
  profile (`machine_ratio`; `None` when there was no session check). `path`
  is kept for the chart below.
- `replica_seconds` and `mean_replicas` are taken as `replay` saved them, so
  for these autoscaled runs they cover the replay plus its `tail_s`.

### Lines 35–44: the table and the JSON file

```python
lines = ["| run | policy | ok | SLO attainment | TTFT p50 / p95 / p99 (s) | replica-seconds | mean replicas | machine |",
         "|---|---|---|---|---|---|---|---|"]
for r in runs:
    machine = f"{r['machine_ratio']:.0%}" if r["machine_ratio"] else "?"
    lines.append(f"| {r['run'][:15]} | {r['policy']} | {r['ok']}/{r['requests']} | {r['slo_attainment']:.1%} | "
                 f"{r['ttft_p50_s']:.1f} / {r['ttft_p95_s']:.1f} / {r['ttft_p99_s']:.1f} | {r['replica_seconds']:.0f} | "
                 f"{r['mean_replicas']:.2f} | {machine} |")
print("\n".join(lines))
(out / "summary.md").write_text("\n".join(lines) + "\n")
(out / "runs.json").write_text(json.dumps([{k: v for k, v in r.items() if k != "path"} for r in runs], indent=2) + "\n")
```

One table row per run. `r['run'][:15]` is the timestamp part of the folder
name. The TTFT column shows p50, p95 and p99 with failures included: the p99
is where an autoscaler that reacts late shows most, so it belongs in the
table and not only in the JSON file. The machine column shows the session check as a percentage, or `?`
without one; it is there so the reader can see whether a difference between
two runs could be the machine rather than the policy. The table is printed
and written to `summary.md`; `runs.json` gets the same dicts without `path`
(a `Path` object cannot be written as JSON).

### Lines 46–49: matplotlib

```python
import matplotlib   # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt   # noqa: E402
```

Imported here, after the table is written, with the file-only `Agg` backend.
The `noqa: E402` comments tell the linter that these late imports are
intended.

### Lines 51–67: the chart of pods held

```python
fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
shown = {}
for r in runs:
    shown.setdefault(r["policy"], r)          # the first run of each policy
for policy, r in shown.items():
    color = COLORS.get(ROLE.get(policy), INK_2)      # the same color as in the simulated charts
    snaps = [json.loads(line) for line in (r["path"] / "timeline.jsonl").read_text().splitlines()]
    first = min(json.loads(line)["sent_mono"] for line in (r["path"] / "requests.jsonl").read_text().splitlines())
    ax.step([(s["mono"] - first) / 60 for s in snaps], [len(s["pods"]) for s in snaps], where="post",
            color=color, linewidth=2, label=policy)
ax.set_xlim(left=-1)
ax.legend(frameon=False, labelcolor=INK, fontsize=9)
_style(ax, "Pods held during the replay, real cluster (laptop: machinery only)", "minutes from the first request",
       "pods (starting + serving + draining)")
fig.tight_layout()
fig.savefig(out / "replicas.png", dpi=150)
print(f"\nwritten -> {out}")
```

- `shown` keeps the first run of each policy (`setdefault` ignores later
  ones), so the chart has one line per policy. Each line takes the color its
  policy has in the simulated charts (`ROLE` maps the policy to its chart
  role, `COLORS` the role to a color), so KEDA is blue and our controller
  orange everywhere, whatever order the runs are listed in.
- For each, the replica timeline (`timeline.jsonl`, one snapshot of the pods
  per line) is drawn as a staircase of the number of pods, against minutes
  since the run's first request. Both times are on the
  [monotonic clock](00-index.md#concepts-explained-once-here-pages-link-back),
  so the subtraction is safe. The timeline runs on for `tail_s` after the
  last request, so the chart also shows how long each policy holds its
  replicas once the traffic has stopped.
- The pods counted are all that hold resources (starting, serving and
  draining), the same definition of cost as everywhere else. The title
  repeats "laptop: machinery only", so the chart cannot be mistaken for a
  savings result when it is seen out of context.
