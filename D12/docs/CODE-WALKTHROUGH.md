# Code walkthrough: follow the data

This document follows the data through the code, in the order the computer runs it. You start
where you type a command, and every section says **what comes in, what the function does to
it, and what goes out**. Real numbers from the real code are shown at each step.

All paths are relative to the `D12/` folder. `forecaster.py:66` means file
`autoscaler/forecaster.py`, line 66 (in VS Code: open the file, press Ctrl+G, type 66).

Simulated results are labelled SIMULATED. The examples marked "example run" come from running
the real code on one hour of the test days (day 50, 13:00–14:00). They are there to make the
code concrete; the project's results come from the full 14 test days.

---

## Contents

0. [The map: 8 files, 5 journeys](#0-the-map)
1. [Python and numpy you need first (10 minutes)](#1-python-and-numpy-you-need-first)
2. [The front door: `__main__.py`](#2-the-front-door-__main__py)
3. [Settings: `config.yaml` → `cfg`](#3-settings-configyaml--cfg)
4. [Journey A: `train`, from the traffic file to saved models](#4-journey-a-train)
5. [Journey B: `simulate`, one autoscaler on 14 days](#5-journey-b-simulate)
6. [The autoscalers: `policies.py`](#6-the-autoscalers-policiespy)
7. [Journey C: `benchmark`, every autoscaler at every setting](#7-journey-c-benchmark)
8. [Journey D: `sensitivity` and `unseen`](#8-journey-d-sensitivity-and-unseen)
9. [Journey E: `demo` on the real Kubernetes cluster](#9-journey-e-demo-on-the-real-cluster)
10. [Where every number on the slides comes from](#10-where-every-number-on-the-slides-comes-from)
11. [What you can skip](#11-what-you-can-skip)

---

## 0. The map

```
                 you type:  uv run python -m autoscaler <command>
                                        │
                                 __main__.py  main()            ← front door: picks the command
                                        │
                      settings.py  load_settings()  ← config.yaml becomes `cfg`
                                        │
     ┌──────────────┬───────────────────┼───────────────────┬───────────────────┐
   train          simulate            benchmark        sensitivity/unseen       demo
     │               │                    │                  │                    │
 forecaster.py   benchmark.py        benchmark.py       (benchmark again,     cluster.py
   train()        simulate()        run_benchmark()     other settings)       demo()
     │               │                    │                                       │
  trace.py        trace.py           54 × simulate()                         trace.py
  (requests)      (requests)              │                                  (requests)
     │               │               write_report()                               │
 simulator.py    policies.py              │                                policies.py
 demand()        build_policy()      results/equal_slo.md                  build_policy()
     │               │               docs/figures/*.png                           │
 saved models   simulator.py                                              real Kubernetes
 data/forecasters/   Simulation.run()                                     (kubectl scale)
                     │
                 summary: % in SLO, replica-hours
```

| File | Lines | Its one job |
|---|---|---|
| `config.yaml` | 90 | Every number that can change a result |
| `autoscaler/__main__.py` | 165 | The commands you can type |
| `autoscaler/settings.py` | 42 | Load `config.yaml` into `cfg` |
| `autoscaler/trace.py` | 89 | Load the BurstGPT requests |
| `autoscaler/forecaster.py` | 274 | The 25 inputs, training, and predicting the peak |
| `autoscaler/policies.py` | 199 | The autoscalers: how many servers now? |
| `autoscaler/simulator.py` | 337 | Fake GPU servers that serve the requests |
| `autoscaler/benchmark.py` | 249 | Run everything, build the table and charts |
| `autoscaler/cluster.py` | 234 | The same autoscaler on real Kubernetes |

**The one design rule that ties it together:** an autoscaler (a "policy") only ever receives an
`Observation` (what is happening now) and returns **one number** (how many servers). It never
talks to Kubernetes or to the simulator. So the same policy code runs in the simulator and on
the real cluster.

---

## 1. Python and numpy you need first

Six ideas explain almost every line of this project.

### 1.1 `class`, `self` and inheritance

```python
class HpaPolicy:                       # a blueprint
    def __init__(self, cfg, p):        # runs once when one is made
        self.p = p                     # `self.x` = a value this object keeps
    def desired_replicas(self, obs):   # a function the object has
        ...

class KedaPolicy(HpaPolicy):           # KEDA is an HpaPolicy, with one part changed
    def recommend(self, obs):          # only this function is different
        ...
```

`KedaPolicy(HpaPolicy)` means: **take everything from `HpaPolicy`, then replace what I write
here.** `super().__init__(p)` means "run the parent's `__init__` too".

### 1.2 Dots follow the settings file

`cfg.replica.slots` means "in `cfg`, open `replica`, read `slots`" → 4.

### 1.3 numpy works on whole columns at once

```python
t = np.array([100, 205, 210, 260, 400])   # 5 arrival times
t - 200                                   # → [-100, 5, 10, 60, 200]   (every value at once, no loop)
```

### 1.4 True/False filters (masks)

```python
t >= 200                    # → [False, True, True, True, True]   one answer per row
t[t >= 200]                 # → [205, 210, 260, 400]              keep the True rows
(t >= 200) & (t < 300)      # & = AND → [F, T, T, T, F]
```

You will see this everywhere: build a True/False column, then keep the True rows.

### 1.5 `lambda` = a tiny function without a name

```python
increase = lambda key, w: history[key] - history[key][back(w // step)]
# the same as:
def increase(key, w):
    return history[key] - history[key][back(w // step)]
```

### 1.6 Running totals ("counters")

Servers report **totals that only go up**, like a car's odometer. To get "requests in the last
60 s" you subtract: `total now − total 60 s ago`. The forecaster is built on this.

| time | requests so far | completed so far |
|---|---|---|
| 2725 s | 1720 | 1716 |
| 2730 s | 1725 | 1720 |

Requests in the last 5 s = 1725 − 1720 = **5**. Requests in the system now = 1725 − 1720 = **5**.

---

## 2. The front door: `__main__.py`

**You type:** `uv run python -m autoscaler simulate --set policy.name=keda`

**`__main__.py:145` `main()`**
1. `:146–158` describe the commands and their options (`--set`, and `--minutes`/`--load` for the demo).
2. `:159` reads what you typed: `args.command = "simulate"`, `args.set = ["policy.name=keda"]`.
3. `:160` `args.fn(load_settings(args.set), args)`: load the settings with your changes
   (section 3), then run the function for that command.

| Command | Function | Goes to | Section |
|---|---|---|---|
| `fetch-trace` | `cmd_fetch_trace` `:133` | `trace.fetch_trace` | 4 |
| `train` | `cmd_train` `:23` | `forecaster.train` | 4 |
| `simulate` | `cmd_simulate` `:33` | `benchmark.simulate` | 5 |
| `benchmark` | `cmd_benchmark` `:41` | `benchmark.run_benchmark`, `write_report` | 7 |
| `report` | `cmd_report` `:48` | `benchmark.write_report` | 7 |
| `sensitivity` | `cmd_sensitivity` `:54` | train + benchmark, three times | 8 |
| `unseen` | `cmd_unseen` `:82` | accuracy + benchmark on files 2 and 3 | 8 |
| `demo` | `cmd_demo` `:139` | `cluster.demo` | 9 |

`:163` `if __name__ == "__main__":`: only run `main()` when started as a program. It matters
because the benchmark starts worker processes that import this file again.

---

## 3. Settings: `config.yaml` → `cfg`

**In:** `config.yaml` plus your `--set` changes. **Out:** `cfg`, used by every other function.

**`settings.py:26` `load_settings(overrides)`**
1. `:27` read `config.yaml` into nested dictionaries.
2. `:28–36` apply each override, e.g. `"replica.startup_s=120"`: split at `=`, walk down
   `replica` → `startup_s`, replace the value. A misspelled name fails loudly (`:33–35`).
3. `:37` `_to_object(data)` (`:17`): turn the dictionaries into objects, so you can write
   `cfg.replica.startup_s` instead of `data["replica"]["startup_s"]`.

**`settings.py:40` `policy_settings(cfg)`**: return the settings line of the chosen
autoscaler. If `cfg.policy.name` is `"predictive"`, it returns
`{features: rate_length, quantile: 0.9, target_per_replica: 3, scale_down_window_s: 60, control_period_s: 5}`.
That object is called `p` everywhere.

The most important settings (`config.yaml`):

| Setting | Value | Meaning |
|---|---|---|
| `replica.prefill_base_s`, `prefill_s_per_token` | 0.11, 0.0045 | time to first token alone = 0.11 + 0.0045 × question tokens (measured) |
| `replica.tpot_s` | 0.022 | 22 ms per answer token, alone (measured) |
| `replica.slots` | 4 | requests running at once per server |
| `replica.batch_slowdown` | 0.37 | each extra running request slows all by 37% |
| `replica.startup_s` | 50 | **assumed** GPU server startup |
| `metrics.scrape_interval_s` | 5 | load is read every 5 s |
| `metrics.hpa_sync_s` | 15 | HPA/KEDA decide every 15 s |
| `forecast.horizon_s` | 60 | predict the peak of the next 60 s |
| `forecast.train_days` / `test_days` | [0, 40] / [47, 61] | days 0–39 to learn, 47–60 to test |
| `policy.*` | | each autoscaler's settings |
| `benchmark.families` | | which settings each autoscaler is run at |

---

## 4. Journey A: `train`

**Command:** `uv run python -m autoscaler train` (about 90 s)
**In:** `data/BurstGPT_1.csv` (1.4 million requests). **Out:** 14 model files in
`data/forecasters/h60/` and `results/forecast_report.json`.

```
cmd_train  →  forecaster.train(cfg)
                 for each input set (rate, rate_length):
                    dataset(train days) ─┬─ trace.load_days        requests
                                         ├─ history_from_trace     running totals every 5 s
                                         ├─ features_from_history  25 numbers per 5 s
                                         └─ peak_ahead(demand)     the right answer
                    dataset(test days)    (same, for days 47–60)
                    for each quantile:  fit trees → test → save
```

### 4.1 Loading the requests: `trace.py`

**`trace.py:65` `load_days(cfg, first_day, end_day)`** turns days into seconds
(`DAY_S = 86400`) and calls `load_window`.

**`trace.py:44` `_columns(cfg)`**: read the whole CSV once (1.4 M rows), keep three columns
(`Timestamp`, `Request tokens`, `Response tokens`), and save them as a fast `.npz` file next
to the CSV, so later runs skip reading the CSV.

**`trace.py:70` `load_window(cfg, start_s, duration_s, keep_fraction)`**: cut out one stretch
of time and clean it.

| Line | Does | Why |
|---|---|---|
| keep = ... | rows inside the window **and** with more than 0 answer tokens | 0-token answers failed in the real service |
| `t = ... - start_s + rng.random(...)` | time from the window start, plus a random 0–1 s | the file only has whole seconds; real users don't click in sync |
| `np.clip(..., 1, 2048)` / `(..., 1, 512)` | cap questions at 2048 tokens, answers at 512 | our server's memory; about 1% are longer |
| `if keep_fraction < 1` | keep a random share | lighter traffic for the laptop demo |
| `argsort` | sort by time again | the random 0–1 s can swap neighbours |

The random numbers come from `cfg.seed` (0), so every run gets the same "random" values.

**Out:** a `Workload` (`trace.py:21`): three aligned columns `t`, `input_tokens`,
`output_tokens`, and `duration_s`.

Example run (busiest hour of day 50): 2,449 requests; the first is `t=0.3 s, question 2048,
answer 51`.

### 4.2 Running totals every 5 s: `forecaster.py:52` `history_from_trace`

**In:** the `Workload`. **Out:** five columns, one value per 5 s.

| Line | Does |
|---|---|
| `:55` | the clock: 0, 5, 10, ... seconds |
| `:56` | when each request would finish if served alone (`service_s`, section 5.1) |
| `:58` | `arrived`: how many requests had arrived by each tick (`searchsorted` counts them) |
| `:59` | `finished`: how many had finished |
| `:60–62` | running totals of question tokens and answer tokens |
| `:63` | `in_system = arrived − finished` |

Example run at t = 2730 s: requests 1725, completed 1720, in system **5**.

### 4.3 The 25 inputs: `forecaster.py:66` `_feature_columns`

This is the heart of the forecaster. It is written **once** and used by both training (`:96`)
and live forecasting (`:267`). Only two helpers differ between the two:

- `increase(key, w)`: how much a running total grew in the last `w` seconds
- `recent_max(w)`: the highest in-system count in the last `w` seconds

In training (`:98–99`) they work on whole columns; live (`:269–270`) on single numbers.
Writing the formulas once means the model is always fed numbers computed exactly the way it
was trained.

Example run, t = 2730 s (all values real):

| Line | Inputs | # | Example value |
|---|---|---|---|
| `:74` | in system now, max of last 30 s, max of last 2 min | 1–3 | 5, 6, 9 |
| `:75` | requests per second, over 5 / 15 / 30 / 60 / 120 / 300 / 900 s | 4–10 | 1.00, 1.00, 0.93, 0.87, 0.85, 0.88, 0.57 |
| `:76` | **switch:** the "rate" set stops here (10 inputs) | | |
| `:78` | question tokens per second, same 7 windows | 11–17 | 763.6 … 633.1 |
| `:79` | mean question length, over 30 s and 300 s | 18–19 | 736, 996 |
| `:77`, `:80` | mean answer length of finished requests, 60 / 300 / 900 s | 20–22 | 79, 92, 86 |
| `:81–85` | implied load, over 15 / 60 / 300 s | 23–25 | 5.33, 4.75, 5.84 |

Check two by hand:
- #4: (1725 − 1720) ÷ 5 s = **1.00** requests per second.
- #23 (implied load) = 0.11 × rate + 0.0045 × question tokens per second + 0.022 × rate × mean
  answer length = 0.11 × 1.00 + 0.0045 × 713 + 0.022 × 1.00 × 91.6 = 0.11 + 3.21 + 2.01 =
  **5.33**. It means "if every request ran alone, about 5.3 would be in the system".

Why several windows? Short ones (5 s) catch a sudden jump, and long ones (15 min) show the
usual level. Comparing them shows the trend: 1.00 per second now against 0.57 over 15 minutes
means **traffic is rising**.

**`forecaster.py:89` `features_from_history`** calls `_feature_columns` with the column
versions of the helpers and stacks the 25 columns into a table: one row per 5 s, 25 columns.

### 4.4 The right answer: `peak_ahead` and `demand`

**`simulator.py:70` `demand(workload, replica_cfg)`**: for every second, how many requests
**would** be in the system if each were served at once, alone. A request that is there for
0.3 s of a second adds 0.3. Example: a request arriving at 10.4 s that takes 5.0 s alone adds
0.6 to second 10, 1 to seconds 11–14, and 0.4 to second 15. It depends only on the traffic,
not on any autoscaler, which is why it is the thing to forecast.

**`forecaster.py:104` `peak_ahead(demand, cfg)`**: for every 5 s tick, the **highest** demand
of the next 60 s. `:108` pads the end with zeros; `:109` slides a 60 s window along and takes
each window's maximum, keeping every 5th value (one per tick).

Example run: at t = 2730 s, now 5, peak in the next 60 s **9.7**.

**`forecaster.py:112` `dataset(cfg, days, feature_set)`** puts 4.1–4.4 together and returns
`(25 inputs, load now, true peak)` for every tick.

### 4.5 Training: `forecaster.py:158` `train`

| Line | Does |
|---|---|
| `:166` | for each input set: `rate` (10 inputs), `rate_length` (25) |
| `:167` | build the training table from days 0–39 |
| `:170–172` | keep every moment with load, but only 10% of empty ones (nights would dominate) |
| `:173` | the answer to learn is the **ratio** `log((peak + 1) / (now + 1))`, not the peak |
| `:174–175` | build the test table from days 47–60; score only moments with load |
| `:176–178` | once: score "next minute = now" (what a reactive autoscaler assumes) |
| `:179–182` | for each quantile 0.5 … 0.99: fit `HistGradientBoostingRegressor(loss="quantile")` |
| `:183` | turn the predicted ratio back into a peak: `(now + 1) × e^ratio − 1` |
| `:184–186` | save the model, with a "fingerprint" of the settings it was trained with |
| `:187–190` | score it and print one line |

Why a ratio? Trees cannot predict a value bigger than any they were trained on. A ratio
("1.9 times now") learned at 5 requests also works at 500.

**Scoring: `forecaster.py:131` `pinball_loss` and `:138` `score`**
- pinball loss: a forecast too low costs `q` per request, too high costs `1 − q`. At q = 0.9,
  too low is 9 times worse than too high, which teaches the model to aim high 90% of the
  time. This is the "forecast error" bar chart (slide 7).
- coverage: how often the forecast was high enough. At q = 0.9: **92%**. For "next minute =
  now": **13%**.

**Out:** `data/forecasters/h60/rate-q0.9.pkl`, `rate_length-q0.9.pkl` and the others (14
files), plus `results/forecast_report.json`.

### 4.6 Using the model live: `forecaster.py:229` `Forecaster`

| Line | Does |
|---|---|
| `:242` `load` | open the saved model; `:249` refuse it if trained with other settings |
| `:256` `predict(obs)` | called every 5 s with what is happening now |
| `:258–264` | add the newest totals to a 15-minute memory; drop the oldest |
| `:267–271` | compute the same 25 inputs, from the memory |
| `:272` | the trees give the ratio (through `FastTrees`, `:196`: the same trees, 20 times faster) |
| `:273` | ratio → peak |

Example run (t = 2730 s, now 5, true peak 9.7):

| Model | Ratio | Forecast | Servers: ceil(max(forecast, 5) ÷ 3) |
|---|---|---|---|
| q = 0.5 | +0.36 | 7.6 | 3 |
| **q = 0.9** | **+0.58** | **9.7** | **4** |
| q = 0.99 | +1.09 | 16.9 | 6 |
| KEDA (load now only) | | | ceil(5 ÷ 3) = 2 |

---

## 5. Journey B: `simulate`

**Command:** `uv run python -m autoscaler simulate --set policy.name=keda`
**In:** the 14 test days, one autoscaler. **Out:** one line: % of requests in SLO and
replica-hours. **SIMULATED.**

```
cmd_simulate (__main__.py:33)
  → benchmark.simulate (benchmark.py:39)
       workload = load_days(cfg, 47, 61)               316,224 requests
       policy   = build_policy(cfg)                    the chosen autoscaler (section 6)
       Simulation(cfg, policy, workload).run()         section 5.2
  → summary_line: "in SLO 98.2%, 806 replica-hours ..."
```

### 5.1 How long a request takes: `simulator.py:49–67`

| Function | Formula | Example (question 746, answer 71 tokens) |
|---|---|---|
| `prefill_s` `:60` | 0.11 + 0.0045 × question tokens | 0.11 + 3.36 = **3.47 s** to the first token |
| `service_s` `:65` | prefill + 0.022 × (answer tokens − 1) | 3.47 + 1.54 = **5.01 s** in total |
| `slowdown` `:49` | 1 + 0.37 × (running − 1) | 4 running → each runs at 1 ÷ 2.11 of full speed |
| `utilization` `:54` | 1 − (1 − 0.62)^running | 62% with 1 request, 98% with 4: why CPU is a poor signal |

These are the times **alone on an idle server**. Sharing a server makes each request slower
(`slowdown`).

### 5.2 The simulation: `simulator.py:122` `Simulation`

**The big idea: "discrete-event".** The clock doesn't tick every millisecond. It **jumps from
one event to the next**. Two weeks of traffic take seconds to simulate.

Events are kept in a **heap** (`self.events`), a list that always hands back the earliest
event first. Each event is `(time, kind, sequence number, payload)`.

| Event | Happens when | Handled by |
|---|---|---|
| request arrives | at its time in the workload | `_arrive` `:180` |
| `REPLICA` | a request on a server reaches its first token or finishes | `_replica_event` `:191` |
| `READY` | a new server finishes starting (50 s ± 5 s after ordering) | `run` `:281` |
| `SCRAPE` | every 5 s: load metrics are read | `_scrape` `:231` |
| `DECIDE` | every 5 s (ours) or 15 s (HPA/KEDA): the autoscaler decides | `run` `:289` |

**`__init__` `:123`**: precompute each request's prefill and total time (`:129–130`) and the
demand (`:131`, for the oracle only); start with 1 server already serving (`:139–142`); set
all counters to 0 (`:143`).

**`run` `:261`: the main loop.** This is where everything happens:

```python
push first SCRAPE at 0 s, first DECIDE at a random moment          # :263–265
while True:                                                        # :268
    if the next request arrives before the next event:
        _arrive(request)                                           # :272–275
    else:
        take the earliest event                                    # :276
        REPLICA → _replica_event: first tokens and finished requests   # :277–280
        READY   → the server starts serving                        # :281–284
        SCRAPE  → _scrape, then schedule the next one in 5 s       # :286–288
        DECIDE  → n = policy.desired_replicas(_observe(now))       # :290
                  keep n between 1 and 64
                  if n changed: _scale_to(n)                       # :291–292
                  schedule the next decision                       # :293
return _result()                                                   # :294
```

### 5.3 Following one request (example run, policy `predictive`)

Request #1700: arrives at **2702.49 s**, question 746 tokens, answer 71 tokens.

1. **`_arrive` `:180`**
   - `:181` pick the ready server with the fewest requests (running + waiting), as an LLM
     gateway would route.
   - `:182–183` add to the counters: `requests += 1`, `prompt_tokens += 746`.
   - `:184–187` the server has a free slot (fewer than 4 running), so `_admit` it now.
     Otherwise it waits in that server's queue (`:189`).

2. **`_admit` `:175`**: write two **milestones** for the request: first token after 3.47 s
   of work, done after 5.01 s of work.

3. **The virtual clock (`_advance` `:159`, `_schedule` `:168`).** Each server has its own
   clock that runs **slower when it's shared**: with 2 running it advances 1 ÷ 1.37 seconds
   per real second; with 4, 1 ÷ 2.11. Milestones are set in this server-clock time. When a
   request joins or leaves, only the clock's speed changes. `_schedule` works out when, in
   real time, the next milestone will be reached at the current speed, and pushes a
   `REPLICA` event for then. `version` (`:170`) cancels old events when the speed changes.

4. **`_replica_event` `:191`** at **2706.74 s**: the first-token milestone is reached
   → `first_token_at[1700] = 2706.74` (`:196–198`).

5. **`_replica_event`** again at **2708.28 s**: the done milestone is reached
   → `done_at[1700] = 2708.28`; `completed += 1`, `generation_tokens += 71`; the slot
   frees up, and the next request in that server's queue is admitted (`:199–204`).

6. **`_result` `:296`**, at the very end, scores it:
   - TTFT = 2706.74 − 2702.49 = **4.25 s**. Limit (`ttft_limit_s` `:333`) = 5 × 3.47 =
     17.3 s. OK. It took 4.25 s, not 3.47 s, because it shared the server.
   - TPOT = (2708.28 − 2706.74) ÷ 70 = **22 ms**. Limit 100 ms. OK.
   - **In SLO: yes.**

At that moment: 5 servers serving, 7 requests in the system, and the autoscaler wanted 5.

### 5.4 What the autoscaler sees: `_scrape` `:231` and `_observe` `:242`

**`_scrape`** (every 5 s) records a snapshot: the time, a copy of the 4 counters, each
server's busy time, and requests in the system (running + waiting on all servers). It also
adds one row to the timeline that the surge chart (slide 11) is drawn from.

**`_observe`** builds the `Observation` (`policies.py:34`) handed to the autoscaler:

| Field | Value | Who uses it |
|---|---|---|
| `now_s`, `scrape_s` | the time, and the time of the last snapshot (up to 5 s old) | all |
| `replicas` | servers starting or serving | HPA/KEDA |
| `in_system` | requests running or waiting | KEDA, ours |
| `counters` | the 4 running totals | ours (the forecaster) |
| `utilization` | each server's CPU % over the last 15 s | CPU HPA |
| `future_peak` | **the real future**: the true peak of the next 60 s | oracle only |

The autoscaler sees only what a real one could, except the oracle, which exists to show the
best possible result.

### 5.5 Acting on a decision: `_scale_to` `:209`

- **More servers** (`:215–218`): create them now (cost starts now) and schedule `READY` in
  50 s ± 5 s.
- **Fewer servers** (`:219–227`): pick victims the way Kubernetes does: servers still starting
  first, then the most recently ready. A starting or idle server is deleted at once. A busy one
  is **drained**: it takes no new requests, finishes its current ones, and still costs money
  until it's empty (`:205–206`).

### 5.6 The score: `_result` `:296`

- **SLO** (`:298–303`): TTFT within 5 × the request's prefill alone **and** TPOT at most
  100 ms. One-token answers have no TPOT, so they pass that part.
- **Cost** (`:305–314`): every second each server existed (starting + serving + draining),
  added up. Divided by 3600 = **replica-hours**.
- **Out:** `Result` (`:114`): per-request TTFT, TPOT, OK, the timeline, and the summary
  (`slo_attainment`, `replica_hours`, `mean_replicas`, `peak_replicas`, ...).

Example run, the same busy hour for both (SIMULATED, one hour, starting from 1 server; not
the project's result):

| | Requests | In SLO | Replica-hours | Peak servers |
|---|---|---|---|---|
| KEDA | 2,449 | 93.96% | 9.41 | 22 |
| ours | 2,449 | 95.35% | 7.16 | 23 |

---

## 6. The autoscalers: `policies.py`

Every autoscaler has `period_s` (how often it's asked) and `desired_replicas(obs)` (the
answer). `build_policy` (`:184`) picks one by name (section 3).

### 6.1 Scale-down memory: `RecentHighest` `:46`

It remembers every answer from the last `window_s` seconds and returns the **highest**. So a
server is removed only if **nothing in that window** needed it. KEDA and HPA: 300 s. Ours:
60 s.

`:55–59`: add the new answer, drop answers older than the window, return the maximum.

### 6.2 Kubernetes' HPA: `HpaPolicy` `:72`

```python
def desired_replicas(self, obs):                                   # :81
    wanted = max(self.recommend(obs), 1)                           # the subclass's formula
    held = self.window.highest(obs.now_s, wanted)                  # remember it (300 s)
    if wanted > obs.replicas:                                      # going up:
        return min(wanted, max(2 * obs.replicas, obs.replicas + 4))     # at most double, or +4
    return min(obs.replicas, held)                                 # going down: only to the 300 s max
```

`period_s` = 15 s (`hpa_sync_s`). The "at most double or +4" and "ignore within 10%"
(`HPA_TOLERANCE`, `:29`) rules are Kubernetes' documented behaviour.

**`KedaPolicy` `:91`** (the request count):
```python
if abs(in_system / (target × replicas) − 1) <= 0.1:  keep replicas     # within 10%
return ceil(in_system / target)                                         # e.g. ceil(7 / 3) = 3
```

**`HpaCpuPolicy` `:100`** (CPU): `ceil(replicas × average CPU ÷ target CPU)`. CPU can't go
above 100%, so at a 50% target the ratio is at most 2. That is why it climbs step by step
(38 s against KEDA's 6 s).

### 6.3 Ours: `ForecastPolicy` `:119` and `PredictivePolicy` `:144`

```python
def desired_replicas(self, obs):                                   # :138
    peak = max(self.forecast_peak(obs), obs.in_system)             # :139  never below the load now
    wanted = max(ceil(peak / self.p.target_per_replica), 1)        # :140  e.g. ceil(9.7 / 3) = 4
    return self.window.highest(obs.now_s, wanted)                  # :141  60 s scale-down memory
```

- `max(forecast, now)`: if the forecast is wrong and too low, we are never worse than KEDA
  would be.
- Up: at once, every 5 s. Down: only after 60 s with nothing needing that server.
- `PredictivePolicy` (`:144`) gets `forecast_peak` from the trained model (`:151` load,
  `:154` predict; section 4.6).

**The other two use the same `ForecastPolicy`, with a different forecast:**
- `EwmaUcbPolicy` `:157`: no training. It smooths the load (`level`), tracks its trend and how
  much it jumps around (`spread`), and forecasts level + trend × 12 steps + k × spread.
- `OraclePolicy` `:177`: uses `obs.future_peak`, the real future. Only possible in the
  simulator; it is the best any forecaster could do.

`StaticPolicy` `:62`: always the same number.

---

## 7. Journey C: `benchmark`

**Command:** `uv run python -m autoscaler benchmark` (about 6 min)
**Out:** `results/benchmark/runs.jsonl`, `results/equal_slo.md`, charts in `docs/figures/`.
**SIMULATED.**

### 7.1 Every autoscaler at every setting: `benchmark.py:60` `run_benchmark`

1. `:64–67`: read `benchmark.families` in `config.yaml` (`:74–82`) and make one job per
   setting: static 7, CPU HPA 7, KEDA 8, KEDA with a 60 s window 8, EWMA 6, ours (rate only)
   7, ours 7, oracle 4 = **54 simulations**.
2. `:70–71`: run them 12 at a time in parallel (`ProcessPoolExecutor`).
3. Each job, **`_run_one` `:51`**: load the settings with that job's changes
   (`--set policy.name=keda`, `--set policy.keda.target_per_replica=1.5`), call `simulate`
   (section 5), return the summary.
4. `:75`: save one line per run to `runs.jsonl`.

The real KEDA runs (SIMULATED, 14 test days):

| target per replica | 3 | 2.5 | 2 | 1.5 | 1.25 | 1 | 0.75 | 0.5 |
|---|---|---|---|---|---|---|---|---|
| in SLO | 95.12% | 96.37% | 96.86% | 98.26% | 98.51% | 98.56% | 99.40% | 99.42% |
| replica-hours | 654 | 696 | 750 | 820 | 905 | 977 | 1216 | 1552 |

### 7.2 Comparing at the same SLO: `frontier` `:92` and `cost_at` `:103`

**`frontier`**: sort a family's runs from cheapest up, and keep only those better than every
cheaper one. More money then always buys a higher % in SLO: the curve on slide 10.

**`cost_at(front, level)`**: the cost at exactly, say, 98%, found by drawing a straight line
between the two runs either side. If no run reaches the level: `None`, "not reached". It
never guesses beyond the data.

Worked example at **98%**, with the real numbers:
- **KEDA:** between 96.86% (750 h) and 98.26% (820 h). 98% is 81% of the way along:
  750 + 0.81 × 70 = **807 h**.
- **Ours:** between 97.75% (674.5 h, q = 0.9) and 98.22% (710.5 h, q = 0.95). 98% is 53% of
  the way along: 674.5 + 0.53 × 36 = **693 h**.
- 693 ÷ 807 = 0.86, so **14% fewer**. That is the 98% column of slide 10.

### 7.3 The table and charts: `write_report` `:230`

- `markdown_table` `:122` → `results/equal_slo.md` (the table on slide 10).
- `frontier_chart` `:168` → `docs/figures/frontier.png` (slide 10) and `ablation.png` (slide 12).
- `surge_chart` `:193` → `surge.png` (slide 11): finds the busiest minute of the test days and
  plots the servers held by KEDA, ours and the oracle around it.
- `forecast_chart` `:211` → `forecast.png` (slide 7): the pinball bars from
  `forecast_report.json`.

---

## 8. Journey D: `sensitivity` and `unseen`

**`cmd_sensitivity` `__main__.py:54`** (about 15 min, SIMULATED): for startup 10, 50 and 120 s:
1. `:64–66` change `replica.startup_s`, and set the forecast horizon to startup + 10 s
   (the forecast must look as far ahead as a server takes to start).
2. `:68` retrain the forecaster for that horizon.
3. `:69` benchmark KEDA, ours and the oracle.
4. → `results/sensitivity.json`: 9%, 19%, 28% fewer replica-hours at 97% (slide 12).

**`cmd_unseen` `__main__.py:82`** (about 20 min, SIMULATED): for files 2 and 3 of BurstGPT,
recorded later:
1. `:99–101` download the file if it's missing.
2. `:102–103` point `trace.path` and `test_days` at it.
3. `:107–116` score the **unchanged** models on it: coverage 90% (file 2), 78% (file 3).
4. `:118` benchmark CPU HPA, KEDA, ours and the oracle on it.
5. → `results/unseen.json`.

---

## 9. Journey E: `demo` on the real cluster

**Command:** `uv run python -m autoscaler demo --minutes 6 --load 0.2` (cluster set up as in
`kubernetes/README.md`). **REAL**, not simulated.

```
cluster.demo (cluster.py:160)
  ├─ policy = build_policy(cfg)                 the SAME class as in the simulator (:165)
  ├─ workload = load_window(day 28, 6 min, keep 20%)   shorter requests (:169–170)
  ├─ kubectl: remove any KEDA object, scale to 1, wait  (:174–176)
  ├─ thread: control_loop (:183)   every 5 s:  look → decide → kubectl scale
  └─ main:   send_trace (:134)     send each request at its recorded time
  → score: in SLO, average replicas → results/demo_<policy>.json
```

| Function | Does |
|---|---|
| `kubectl` `:47` | runs `kubectl --context kind-pas ...`: never any other cluster |
| `scale` `:53` | `kubectl scale deployment llm-server --replicas=n`, the number Kubernetes' own HPA would set |
| `pods` `:57` | counts pods starting, serving and draining |
| `keda_object` `:68` | for `policy.name=keda`: the real KEDA config. Our code then only watches |
| `Counters` `:90` | the 4 running totals. llama.cpp doesn't count requests, so the load generator does, where an API gateway would |
| `send_one` `:107` | one streaming request to llama.cpp; records TTFT and TPOT |
| `send_trace` `:134` | sends every request at its time, without waiting for answers (`:152–153`) |
| `control_loop` `:183` | every 5 s: read the counters and pods (`:189`), build an `Observation` (`:193`), call `policy.desired_replicas` (`:195`), `scale` if the answer changed (`:196–199`), print a line |
| `:221–228` | at the end: count requests in SLO and average replicas, the same rules as the simulator |

---

## 10. Where every number on the slides comes from

| Number | Made by | Saved in |
|---|---|---|
| 92% coverage, 13% for "next minute = now" | `forecaster.train` → `score` | `results/forecast_report.json` |
| forecast error bars (slide 7) | `pinball_loss` → `forecast_chart` | `docs/figures/forecast.png` |
| 615 / 693 / 914 vs KEDA 757 / 807 / 1102 | `run_benchmark` → `cost_at` → `markdown_table` | `results/equal_slo.md` |
| cost vs slow-answers curves (slide 10) | `frontier_chart` | `docs/figures/frontier.png` |
| the surge chart (slide 11) | `surge_chart` | `docs/figures/surge.png` |
| 9% / 19% / 28% by startup | `cmd_sensitivity` | `results/sensitivity.json` |
| 6% / 1% from lengths (slide 12) | the `predictive (rate only)` family | `results/equal_slo.md`, `docs/figures/ablation.png` |
| files 2 and 3 | `cmd_unseen` | `results/unseen.json` |
| real cluster 1.99 vs 1.72 replicas | `cluster.demo` | `results/real_cluster/`, `results/demo_predictive.json` |
| 0.11 s, 0.0045 s, 0.022 s, 0.37, 62% | measured on the laptop testbed (the main repo's `NOTES.md`) | `config.yaml` `replica:` |
| 50 s startup | **assumed** | `config.yaml:25` |

---

## 11. What you can skip

These are plumbing. They don't change what the project does:

- `FastTrees` (`forecaster.py:196`): the same trees, made 20 times faster. A test checks it
  gives the same answers as scikit-learn.
- `_fingerprint`, `check_windows`, `model_path`: safety checks and file names.
- `demand`'s internals (`simulator.py:79–91`): the result matters (section 4.4), the array
  tricks don't.
- `_new_chart`, `_save`, colours: chart styling.
- `send_one`'s streaming details: reading the server's reply word by word.

**Suggested reading order:** sections 1 → 4.3 → 6 → 5.2–5.3 → 7.2. That is the core in about
an hour. Then open each file next to this document and follow the line numbers.

**To see it with your own eyes**, run from `D12/`:
```
uv run python -m autoscaler simulate --set policy.name=keda
uv run python -m autoscaler simulate --set policy.name=predictive
uv run python -m autoscaler report
```
The first two take a minute or two each (SIMULATED, 14 days). The third prints the table from
the saved benchmark in a second.
