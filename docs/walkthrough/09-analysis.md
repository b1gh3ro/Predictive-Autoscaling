# Analysis: comparing finished replays

This page covers one file, `src/pas/analysis.py` (`pas analyze`). It reads the result folders that `pas replay` wrote (page 08), recomputes every number from the per-request records, and produces three things in a new `results/` folder: a table with one row per replay, a summary per replica count, and three PNG charts. It is the tool behind the Stage 4 findings: what SLO attainment each fixed replica count reaches, and what it costs.

## `src/pas/analysis.py`

**What this file is for.** A replay saves every request it sent (`requests.jsonl`), a summary (`summary.json`), the resolved config (`config.yaml`) and, if asked, a session check (`session_check.json`: how fast the machine was running compared with the day the capacity profile was measured). `pas analyze` takes any number of these folders and compares them. It never trusts the saved summary: it recomputes everything from the per-request records with the same `replay_summary` function the replayer uses, because summaries written by older code lack fields that were added later. It makes two corrections visible instead of hiding them. First, a failed request (for example one that timed out after 300 s) counts in the TTFT tail at the time it was given up, instead of disappearing from the percentiles. Second, SLO attainment is reported twice: *as measured*, and *machine-adjusted*, with the TTFT limits divided by the session-check ratio. The adjustment exists because the SLO's idle TTFTs come from a profile measured on another day, and this laptop's speed varies by about 30% between sessions (NOTES.md, Stage 3). Runs are grouped by replica count, with the spread between runs of the same count (e.g. the two passes of the ABBA order 1, 2, 3, 4, 4, 3, 2, 1). The output is three light-mode charts plus a `README.md` whose markdown table carries every number in text form.

**Where it fits.** `pas analyze DIRS...` in `cli.py` (page 03) calls `analyze(cfg, paths)`. It reads what `src/pas/replay.py` wrote (page 08), uses `replay.replay_summary` to recompute each run's numbers, `slo.SloModel` (page 08) to re-judge every request, `results.RunDir` (page 06) to create its own output folder (with the config and environment saved next to the results, like every other result), and `util.PasError` for user-facing errors. Its unit tests are at the end of `tests/test_stage4.py` (page 08). It is the only file that imports matplotlib (added to `pyproject.toml`, page 01).

### Lines 1–6: Docstring: what `pas analyze` reads

```python
"""Compare finished replays: one row per run, a summary per setting, and charts.

`pas analyze <results folders...>` reads the replay folders written by
`pas replay` (requests.jsonl, summary.json, session_check.json, config.yaml)
and recomputes everything from the per-request records, so the numbers never
depend on what a replay happened to print.
```

- The module docstring says what the command does: it reads the folders `pas replay` writes and lists the four files it uses.
- "recomputes everything from the per-request records": the records are the raw data; the summary is a derived value computed by whatever code version ran the replay. Recomputing means all runs are judged by the *same* (current) rules, and a summary that was printed or saved with a bug can't leak into the comparison.

### Lines 8–19: Docstring: the two corrections

```python
Two corrections it makes visible instead of hiding:

  Failed requests in the latency tail.  TTFT percentiles over successful
      requests look best exactly when overload is worst (timed-out requests
      vanish). Here a failed request counts with the time it was given up at,
      a lower bound on its TTFT.
  Machine speed.  The SLO's TTFT limits come from the capacity profile,
      measured on another day. If the session check says the machine is now
      25% faster, "5x the idle TTFT" should be 25% tighter to mean the same
      thing. Attainment is reported both as measured and with TTFT limits
      divided by the session ratio (TPOT's fixed 100 ms limit is not scaled).
"""
```

- **Failed requests in the latency tail.** TTFT percentiles are normally computed over requests that got a first token. Under overload, the slowest requests are exactly the ones that time out, so they drop out of the percentiles and the p99 looks *better* the worse the overload is (a *survivorship bias*). Here a failed request counts with its give-up time (its end-to-end time `e2e_s`). That is a **lower bound** on its TTFT: the true TTFT was at least that long, since no token had arrived when the client gave up.
- **Machine speed.** In scaled mode (page 08) the TTFT limit is 5 x the TTFT the same prompt length gets on an idle replica, and that idle TTFT was measured during Stage 3 profiling. If today's session check finds the machine 25% faster (ratio 1.25), every request is processed faster, and the same limit is easier to meet than it was meant to be. Dividing the TTFT limits by the ratio (1 / 1.25 = 0.8, i.e. 20% lower, the docstring rounds this to "25% tighter") keeps "5 x idle" meaning "5 x idle *on today's machine*".
- TPOT's limit is a fixed 100 ms (`slo.tpot_ms`), not derived from the profile, so it is not scaled: scaling it would change the SLO's definition rather than correct for a measurement condition.
- Both numbers are reported, so the adjustment can be checked rather than trusted: if they differ a lot, the conclusion depends on the machine's state.

### Lines 21–33: Imports

```python
from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

import yaml

from pas.config import Config
from pas.replay import replay_summary
from pas.slo import SloModel
from pas.util import PasError
```

- `from __future__ import annotations`: type hints are stored as text and not evaluated at import time (standard in this repo).
- `json` reads `summary.json`, `session_check.json` and the JSON Lines records; `math` gives `math.nan` and `math.isnan`; `defaultdict` (explained at `by_setting`); `Path` for folder paths.
- `yaml` reads the saved `config.yaml`.
- `Config` is the validated config type; `replay_summary` is the replayer's own summary function (one source of truth for how a replay is summarized); `SloModel` turns the SLO config plus the profile into per-request limits; `PasError` is the project's user-facing error.
- matplotlib is *not* imported here: it is imported inside `plot()` only, so importing this module (e.g. in the tests that don't draw) stays fast.

### Lines 35–38: The chart palette

```python
# Reference categorical palette (validated: CVD-safe on a light surface; the two
# low-contrast slots get direct labels and the runs table carries every value).
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e6e5e1"
```

- `SERIES`: four colors for up to four data series (one per replica count in the TTFT chart): blue, orange, green and amber. It is a *categorical* palette: the colors only need to look different from each other, not to suggest an order.
- "CVD-safe": checked to stay distinguishable for the common forms of color-vision deficiency (color blindness), where for example red and green look alike.
- Contrast: the WCAG guideline asks for at least 3:1 contrast between a chart element and its background. Against the background `#fcfcfb`, blue (4.3:1) and orange (3.1:1) pass; green (2.7:1) and amber (2.1:1) don't. That is accepted because color is never the *only* way to tell series apart: the TTFT chart has a legend with each line's replica count, the other two charts use one color only and put text labels on the points, and the README table carries every value as text. (The comment says the low-contrast slots get direct labels; in the TTFT chart they get a legend instead, see chart 3.)
- `SURFACE`: the near-white background; `INK`: near-black for titles and labels; `INK_2`: a dark gray for axis labels and tick numbers (secondary text); `GRID`: a light gray for grid lines and axis lines, so they stay in the background. Naming the colors once means every chart uses the same few.

### Lines 41–52: `load_run`: one replay folder into a dict

```python
def load_run(path: Path) -> dict:
    """One replay folder -> its config, summary, session check and per-request records."""
    if not (path / "requests.jsonl").exists():
        raise PasError(f"{path} is not a replay results folder (no requests.jsonl)")
    session = path / "session_check.json"
    return {
        "name": path.name,
        "config": yaml.safe_load((path / "config.yaml").read_text()),
        "summary": json.loads((path / "summary.json").read_text()),
        "session": json.loads(session.read_text()) if session.exists() else None,
        "records": [json.loads(line) for line in (path / "requests.jsonl").read_text().splitlines()],
    }
```

- Checks first that the folder has a `requests.jsonl`. Without it this is not a replay folder (perhaps a capacity profile or a previous analysis); the check turns what would be a `FileNotFoundError` traceback into a one-line `PasError` that names the folder.
- `session_check.json` is optional: replays run without `--session-check` don't have one, and then `"session"` is `None`.
- `"name"`: the folder name (`path.name`), which starts with a timestamp and identifies the run in the table.
- `"config"`: the saved config, parsed with `yaml.safe_load` (which only builds plain dicts and lists, never arbitrary Python objects). It is kept for reference; no number below reads it.
- `"summary"`: the saved summary. Only its `replicas` field is used (see `run_row`).
- `"records"`: one dict per request. `requests.jsonl` is in *JSON Lines* format, one JSON object per line, which the replayer appends as each request ends (so a crashed replay still keeps everything measured so far). `splitlines()` splits the file into lines and `json.loads` parses each.

### Lines 55–64: `_attainment`: the share of requests that met the SLO

```python
def _attainment(records: list[dict], slo: SloModel, ttft_scale: float = 1.0) -> float:
    """Fraction of all requests meeting the SLO, with TTFT limits multiplied by ttft_scale."""
    ok = 0
    for r in records:
        if not r["ok"] or r["ttft_s"] is None:
            continue
        ttft_ok = r["ttft_s"] <= slo.ttft_limit_s(r["input_tokens"]) * ttft_scale
        tpot_ok = r["tpot_s"] is None or r["tpot_s"] <= slo.tpot_limit_s
        ok += ttft_ok and tpot_ok
    return ok / len(records) if records else math.nan
```

- Counts the requests that met both targets and divides by *all* requests, so a failed request counts as a violation.
- `if not r["ok"] or r["ttft_s"] is None: continue`: a failed request, or one without a first token, can't have met the SLO; it is skipped in the count but stays in the denominator.
- `ttft_ok`: the request's TTFT against its limit. `slo.ttft_limit_s(r["input_tokens"])` is the limit for a prompt of this length (in scaled mode, 5 x the idle TTFT of that length), multiplied by `ttft_scale`, which is 1.0 for "as measured" and `1 / ratio` for "machine-adjusted".
- `tpot_ok`: a request with no TPOT (a 1-token answer has no gaps between tokens) is not judged on TPOT, the same rule as `SloModel.judge`. The TPOT limit is never scaled.
- `ok += ttft_ok and tpot_ok`: in Python, `True` and `False` are the integers 1 and 0, so adding a boolean counts it.
- `math.nan` ("not a number") for an empty run: 0% would claim every request failed, which is false; NaN means "undefined" and the table prints it as `-`.
- This re-implements the comparison in `SloModel.judge` instead of calling it, because `judge` has no way to scale the TTFT limit. If the judging rule changes, both places must change.

### Lines 67–75: `run_row`: recompute one replay's numbers

```python
def run_row(run: dict, slo: SloModel) -> dict:
    """The numbers that describe one replay, recomputed from its per-request records with the
    same replay_summary the replayer uses (summaries saved by older code may lack fields)."""
    recs = run["records"]
    s = replay_summary(recs, run["summary"]["replicas"])
    ttft_all = s["ttft_incl_failures_s"]
    tpot = s["tpot_s"]
    ratio = run["session"]["ratio"] if run["session"] else None
    pods = s.get("requests_per_pod", {})
```

- `replay_summary(recs, run["summary"]["replicas"])`: the replayer's own summary function (page 08), run again over the saved records. The only thing taken from the saved summary is the replica count. Everything else (timeouts, percentiles, cost, placement) comes out of the records, so runs saved by older code, whose summaries lack `timeouts` or `ttft_incl_failures_s`, are judged exactly like new ones.
- `ttft_all`: the TTFT summary *including failures* at their give-up time (the first correction from the docstring). `tpot`: the TPOT summary over successful requests.
- `ratio`: the session check's throughput now divided by the profile's (1.25 = 25% faster today), or `None` without a session check.
- `pods`: how many successful requests each pod served. `.get(..., {})` gives an empty dict if the field is missing, instead of a `KeyError`.

### Lines 76–94: `run_row`: the row

```python
    return {
        "run": run["name"],
        "replicas": s["replicas"],
        "machine_ratio": ratio,
        "requests": len(recs),
        "failed": sum(not r["ok"] for r in recs),
        "timeouts": s["timeouts"],
        "slo_attainment": _attainment(recs, slo),
        # Same, with TTFT limits tightened (or loosened) by the machine's speed today.
        "slo_attainment_machine_adjusted": _attainment(recs, slo, 1 / ratio) if ratio else None,
        "ttft_p50_s": ttft_all.get("p50"), "ttft_p95_s": ttft_all.get("p95"), "ttft_p99_s": ttft_all.get("p99"),
        "tpot_p50_s": tpot.get("p50"), "tpot_p95_s": tpot.get("p95"),
        "replica_seconds": s.get("replica_seconds"),
        "goodput_req_per_s": s.get("goodput_req_per_s"),
        # Placement balance: most / fewest requests on one pod (1.0 = perfectly even).
        "pod_imbalance": (max(pods.values()) / min(pods.values())) if len(pods) > 1 else 1.0,
        "lag_p95_s": s.get("lag_s", {}).get("p95"),
        "generator_lagging": s.get("generator_lagging", False),
    }
```

- One flat dict per run: the table's columns and the content of `runs.json`.
- `"run"`, `"replicas"`, `"machine_ratio"`, `"requests"`: identity and conditions of the run.
- `"failed"`: requests that didn't complete (`not r["ok"]` is `True` = 1 for each). `"timeouts"`: the subset that failed with a timeout error, counted by `replay_summary` from the error text.
- `"slo_attainment"`: as measured. `"slo_attainment_machine_adjusted"`: TTFT limits multiplied by `1 / ratio`, i.e. divided by the ratio; `None` without a session check.
- TTFT p50, p95 and p99 including failures; TPOT p50 and p95. `.get("p95")` returns `None` if the summary has no percentiles (e.g. no successful request), which the table prints as `-`.
- `"replica_seconds"`: the cost. With a fixed replica count it is replicas x the replay's span (first send until the last request ended), computed in `replay_summary`. It is the CPU-laptop stand-in for GPU-hours.
- `"goodput_req_per_s"`: requests that met the SLO per second (as judged by the replayer at the time).
- `"pod_imbalance"`: most / fewest requests served by one pod. 1.0 means the Service spread the load evenly; 2.0 means one pod got twice as many as another. With one pod there is nothing to compare, so 1.0. A high value would mean the replica count isn't the only thing being measured: uneven placement wastes capacity.
- `"lag_p95_s"` and `"generator_lagging"`: how late the load generator sent requests compared with their scheduled times. If the generator itself fell behind, the replay didn't send the trace as recorded, and the run shouldn't be trusted.

### Lines 97–113: `by_setting`: group runs by replica count

```python
def by_setting(rows: list[dict], key: str = "replicas") -> list[dict]:
    """Group runs by a setting: mean of each metric, and the spread (max - min) of SLO attainment."""
    groups: dict = defaultdict(list)
    for r in rows:
        groups[r[key]].append(r)
    out = []
    for value, rs in sorted(groups.items()):
        att = [r["slo_attainment"] for r in rs]
        out.append({
            key: value, "runs": len(rs),
            "slo_attainment_mean": sum(att) / len(att),
            "slo_attainment_spread": max(att) - min(att),   # e.g. the two ABBA passes
            "replica_seconds_mean": sum(r["replica_seconds"] or 0 for r in rs) / len(rs),
            "ttft_p95_s_mean": sum(r["ttft_p95_s"] or 0 for r in rs) / len(rs),
            "timeouts_total": sum(r["timeouts"] for r in rs),
        })
    return out
```

- Groups the rows by a setting (by default `replicas`) and summarizes each group: how many runs, the mean SLO attainment, the **spread** of SLO attainment (largest minus smallest), mean cost, mean TTFT p95 and the total number of timeouts.
- `defaultdict(list)`: a dict that creates a missing key's value on first use by calling `list()`. So `groups[r[key]].append(r)` works even for the first row of a group, without an `if key not in groups` check.
- `sorted(groups.items())`: the groups in increasing order of the setting (1, 2, 3, 4 replicas).
- The spread matters because the Stage 4 measurement runs every replica count twice, in ABBA order (1, 2, 3, 4, then 4, 3, 2, 1). If the machine slowly drifts during the 3-hour run, the two runs of the same count differ, and the spread shows by how much. A difference between replica counts that is smaller than the spread within a count is not a finding.
- `r["replica_seconds"] or 0` and `r["ttft_p95_s"] or 0`: a missing value counts as 0 in the mean. That keeps the function from crashing, but would pull the mean down; with complete runs these values are always present.
- The group summary uses the as-measured attainment only; the machine-adjusted one is per run, in the table.

### Lines 116–127: `_style`: the shared look of every chart

```python
def _style(ax, title: str, xlabel: str, ylabel: str) -> None:
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", color=INK, fontsize=11)
    ax.set_xlabel(xlabel, color=INK_2)
    ax.set_ylabel(ylabel, color=INK_2)
    ax.tick_params(colors=INK_2)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
```

- matplotlib draws a **figure** (the whole image) containing one or more **axes** (one plot area with its x and y axis). `ax` is one axes object; every chart here has exactly one, so one y-axis per chart.
- `set_facecolor(SURFACE)`: the plot area's background.
- `set_title(..., loc="left")`: the title is left-aligned, where reading starts; `INK`, 11 pt.
- Axis labels and tick numbers (`tick_params(colors=...)`) in the secondary gray, so the data stays the most prominent thing.
- `grid(...)`: light gray grid lines to read values off; `set_axisbelow(True)` draws them *behind* the data.
- The top and right *spines* (the box lines around the plot area) are hidden; they carry no information. The left and bottom ones, the actual axes, are drawn in the light grid color.

### Lines 130–138: `plot`: setup

```python
def plot(runs: list[dict], rows: list[dict], out_dir: Path) -> list[Path]:
    """Three PNG charts. Light mode only: they go into the lab notebook and the repo."""
    import matplotlib

    matplotlib.use("Agg")   # draw to files, no window
    import matplotlib.pyplot as plt

    paths = []
    counts = sorted({r["replicas"] for r in rows})
```

- Returns the paths of the three PNG files it wrote. "Light mode only": the charts are images in the lab notebook and the repo, viewed on a light page, so there is no dark variant.
- `matplotlib.use("Agg")`: matplotlib draws through a **backend**. Interactive backends open a window (and need a display); **Agg** (Anti-Grain Geometry) only renders into an in-memory image that can be saved as PNG. It must be chosen before `matplotlib.pyplot` is imported, hence the import order. This works on a headless machine, in WSL and in tests.
- `matplotlib.pyplot` (as `plt`) is the convenience interface that creates figures.
- `counts`: the replica counts present, sorted, without duplicates (a set comprehension `{...}` removes them).

### Lines 140–155: Chart 1: SLO attainment per replica count

```python
    # 1. SLO attainment per replica count, one dot per run.
    fig, ax = plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)
    for r in rows:
        ax.scatter(r["replicas"], 100 * r["slo_attainment"], s=64, color=SERIES[0], zorder=3,
                   edgecolors=SURFACE, linewidths=2)
    for g in by_setting(rows):
        ax.annotate(f"{100 * g['slo_attainment_mean']:.0f}%", (g["replicas"], 100 * g["slo_attainment_mean"]),
                    textcoords="offset points", xytext=(10, 0), va="center", color=INK, fontsize=9)
    ax.set_xticks(counts)
    ax.set_xlim(counts[0] - 0.5, counts[-1] + 0.5)   # keep the outer dots off the plot edge
    ax.set_ylim(0, 105)
    _style(ax, "SLO attainment by replica count (one dot per run)", "replicas", "requests meeting the SLO (%)")
    fig.tight_layout()
    paths.append(out_dir / "slo_attainment.png")
    fig.savefig(paths[-1], dpi=150)
    plt.close(fig)
```

- `plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)`: a new figure (6 x 3.6 inches) with one axes.
- `ax.scatter(x, y, ...)`: one dot per run, at its replica count (x) and its SLO attainment in percent (y). Two runs per count (the ABBA passes) give two dots in one column, so the spread is visible directly. `s=64` is the dot area, `zorder=3` draws the dots above the grid, and the 2-pt `SURFACE`-colored edge separates dots that overlap.
- All dots use one color (`SERIES[0]`): the x axis already says which replica count a dot belongs to.
- `ax.annotate(text, (x, y), textcoords="offset points", xytext=(10, 0), ...)`: puts the group's mean attainment as text (`"87%"`) next to the group. The point `(x, y)` is in data coordinates; `textcoords="offset points"` makes `xytext` an offset from it in *points* (1/72 inch), here 10 pt to the right, so the label sits next to the dots at any axis scale. `va="center"` centers it vertically on the point.
- `set_xticks(counts)`: ticks only at the replica counts measured (no 1.5 replicas). `set_xlim(... - 0.5, ... + 0.5)`: half a step of room on each side so the outer dots aren't cut by the plot edge.
- `set_ylim(0, 105)`: the y axis always starts at 0 (a truncated axis exaggerates differences) and leaves room above 100%.
- `fig.tight_layout()` shrinks the plot area so that titles and labels fit in the image. `fig.savefig(path, dpi=150)` writes the PNG at 150 dots per inch (900 x 540 pixels). `plt.close(fig)` frees the figure; pyplot keeps every figure in memory until it is closed.

### Lines 157–169: Chart 2: cost vs SLO attainment

```python
    # 2. Cost vs SLO attainment: what each replica count buys.
    fig, ax = plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)
    for r in rows:
        ax.scatter(r["replica_seconds"], 100 * r["slo_attainment"], s=64, color=SERIES[0], zorder=3,
                   edgecolors=SURFACE, linewidths=2)
        ax.annotate(f"{r['replicas']}", (r["replica_seconds"], 100 * r["slo_attainment"]),
                    textcoords="offset points", xytext=(8, -3), color=INK, fontsize=9)
    ax.set_ylim(0, 105)
    _style(ax, "Cost vs SLO attainment (labels: replicas)", "cost (replica-seconds)", "requests meeting the SLO (%)")
    fig.tight_layout()
    paths.append(out_dir / "cost_vs_slo.png")
    fig.savefig(paths[-1], dpi=150)
    plt.close(fig)
```

- The trade-off an autoscaler has to beat: x is the cost in replica-seconds, y the SLO attainment. Points further up and left are better (more requests on time for less cost).
- One dot per run, each labeled with its replica count by `annotate`, 8 pt right and 3 pt down from the dot. The labels carry the identity, so one color is enough.
- A static deployment's cost is roughly replicas x replay duration, so the dots line up roughly by replica count; a later autoscaler run is one more dot on this chart, and it wins if it lands above and to the left of the static line.
- `replica_seconds` must exist for every run (it does for any replay with at least one finished request).

### Lines 171–189: Chart 3: TTFT CDF per replica count

```python
    # 3. TTFT distribution per replica count, failures counted at their give-up time.
    fig, ax = plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)
    for i, n in enumerate(counts[:len(SERIES)]):
        vals = sorted(r["ttft_s"] if r["ok"] else r.get("e2e_s") for run in runs if run["summary"]["replicas"] == n
                      for r in run["records"] if (r["ttft_s"] if r["ok"] else r.get("e2e_s")) is not None)
        if not vals:
            continue
        ys = [(k + 1) / len(vals) for k in range(len(vals))]
        # Identity comes from the legend (curves often cross near the middle, where direct labels collide).
        ax.step(vals, ys, where="post", color=SERIES[i], linewidth=2, label=f"{n} replica{'s' * (n > 1)}")
    ax.set_xscale("log")
    ax.set_ylim(0, 1.02)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9, loc="lower right")
    _style(ax, "Time to first token (failures at give-up time)", "TTFT (s, log scale)", "fraction of requests")
    fig.tight_layout()
    paths.append(out_dir / "ttft_cdf.png")
    fig.savefig(paths[-1], dpi=150)
    plt.close(fig)
    return paths
```

- A **CDF** (cumulative distribution function) plots, for every TTFT value t on the x axis, the fraction of requests with a TTFT of at most t. It shows the whole distribution at once: the median is where the curve crosses 0.5, the p95 where it crosses 0.95, and a curve further left is faster.
- `for i, n in enumerate(counts[:len(SERIES)])`: one curve per replica count, each with its own color `SERIES[i]`. Only the first four counts are drawn, since there are four colors; a fifth count would be silently left out of this chart (still in the table).
- `vals`: the TTFT of every request from all runs with `n` replicas, using the give-up time `e2e_s` for failed requests (the same rule as the TTFT-including-failures summary). It is a generator expression with two `for` clauses that read left to right like nested loops: for each run with `n` replicas, for each record in it, keep the value if it is not `None`. `sorted(...)` orders the values.
- `if not vals: continue`: no data for this count, no curve.
- `ys = [(k + 1) / len(vals) ...]`: the *empirical* CDF. After sorting, the k-th value (counting from 0) has k + 1 values at or below it, out of `len(vals)`.
- `ax.step(vals, ys, where="post", ...)`: a staircase line instead of straight segments between points: the fraction jumps at each measured value and stays flat until the next one (`where="post"`), which is exactly what an empirical CDF is. `label=` gives the legend text, e.g. `"1 replica"` or `"3 replicas"` (`'s' * (n > 1)` repeats "s" once when `n > 1` and zero times otherwise, since `True` is 1).
- `set_xscale("log")`: a **logarithmic** x axis, where each step of equal length multiplies the value (0.1 s, 1 s, 10 s, 100 s). TTFTs here range from a fraction of a second on an idle replica to 300 s for timeouts, and a linear axis would squeeze all normal requests into one corner. A log axis shows "how many times slower" evenly.
- `set_ylim(0, 1.02)`: a bit of room above 1.0 so the top of the curves isn't hidden by the frame.
- `ax.legend(...)`: a legend in the lower right, without a frame. The curves get a legend rather than direct labels at their ends because the curves for different replica counts often cross near the middle, where labels would collide. Timeouts show up as a final rise at the give-up time on the right of the chart.

### Lines 192–197: `_fmt`: one table cell

```python
def _fmt(v, pct: bool = False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    if pct:
        return f"{100 * v:.1f}%"
    return f"{v:.3g}" if isinstance(v, float) else str(v)
```

- `None` or NaN (missing or undefined) prints as `-`. `isinstance(v, float)` comes first because `math.isnan` would fail on a string.
- `pct=True`: a fraction as a percentage with one decimal (`0.873` -> `87.3%`). The machine ratio uses it too (`1.23` -> `123.0%`, the same form the session check prints).
- Other floats get 3 significant digits (`:.3g`: `0.4567` -> `0.457`, `312.4` -> `312`); integers and strings print as they are.

### Lines 200–209: `table`: the runs as a markdown table

```python
def table(rows: list[dict]) -> str:
    """Markdown table of the runs (the accessible form of the charts)."""
    cols = [("run", "run", False), ("replicas", "replicas", False), ("machine", "machine_ratio", True),
            ("SLO", "slo_attainment", True), ("SLO adj.", "slo_attainment_machine_adjusted", True),
            ("TTFT p50 s", "ttft_p50_s", False), ("p95", "ttft_p95_s", False), ("p99", "ttft_p99_s", False),
            ("TPOT p95 s", "tpot_p95_s", False), ("timeouts", "timeouts", False),
            ("replica-s", "replica_seconds", False), ("pod imbalance", "pod_imbalance", False)]
    lines = ["| " + " | ".join(c[0] for c in cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(_fmt(r[k], pct) for _, k, pct in cols) + " |" for r in rows]
    return "\n".join(lines)
```

- The table is the accessible form of the charts: every value in the charts is also here as text, readable with a screen reader, searchable, and copyable into NOTES.md.
- `cols`: one tuple per column, `(header, row key, show as percent)`. Defining the columns as data keeps the header, the value and its format together.
- A markdown table is a header row `| a | b |`, a separator row `|---|---|`, then one row per run. `"---|" * len(cols)` repeats the separator cell once per column.
- The last list comprehension builds each row: for each column, the run's value formatted by `_fmt`. `for _, k, pct in cols` unpacks each tuple and ignores the header (`_`).
- Not every row field is a column (e.g. `failed`, `goodput_req_per_s`, the lag); those are in `runs.json`.

### Lines 212–231: `analyze`: the command

```python
def analyze(cfg: Config, paths: list[Path]) -> Path:
    """`pas analyze`: tables and charts for the given replay folders."""
    from pas.results import RunDir

    if not paths:
        raise PasError("give one or more replay results folders, e.g. results/*_replay_stage4")
    runs = [load_run(p) for p in sorted(paths)]
    slo = SloModel.from_profile(cfg)
    rows = [run_row(r, slo) for r in runs]
    groups = by_setting(rows)
    out = RunDir(cfg, "analysis")
    out.write_json("runs.json", rows)
    out.write_json("by_replicas.json", groups)
    charts = plot(runs, rows, out.path)
    (out.path / "README.md").write_text(
        f"# Analysis of {len(runs)} replays\n\nSLO: {json.dumps(slo.describe())}\n\n"
        + table(rows) + "\n\n" + "\n".join(f"![{c.stem}]({c.name})" for c in charts) + "\n")
    print(table(rows))
    print(f"\nresults -> {out.path}")
    return out.path
```

- `RunDir` is imported inside the function (as `cli.py` imports this module), keeping module imports light.
- No folders: a user-facing error with an example. (argparse's `nargs="+"` already prevents this from the command line; the check protects scripts that call `analyze` directly.) The example `results/*_replay_stage4` is a **glob** pattern: the shell expands `*` to every folder name in `results/` that ends in `_replay_stage4`, i.e. all replays of the Stage 4 measurement.
- `sorted(paths)`: the folder names start with a timestamp (`20261011-143005_replay_...`), so sorting by name puts the runs in the order they were measured, which keeps the ABBA order visible in the table.
- `SloModel.from_profile(cfg)`: the SLO from the *current* config and profile, applied to all runs alike, so every run is judged by the same rule even if it was replayed under an older SLO setting.
- `rows`, then `groups`: one row per run, one summary per replica count.
- `RunDir(cfg, "analysis")`: a new folder `results/<timestamp>_analysis_<experiment name>`, with the resolved config and an environment snapshot saved in it like every other result. Then `runs.json` (all rows) and `by_replicas.json` (the groups), and the three charts.
- `README.md`: a title, the SLO used (`slo.describe()` as JSON, so the reader knows the exact limits), the runs table and the charts. `![name](file.png)` is markdown for an image; the paths are relative, so the README shows the charts when the folder is viewed on GitHub or in an editor.
- Finally the table is printed, followed by the output folder, and the path is returned (tests use it).

### Design notes

- **Recompute, don't trust.** Every number comes from the raw per-request records through the replayer's own `replay_summary`, so runs saved by older code are comparable with new ones and all runs are judged under the same, current SLO. The price: if the profile or the SLO config changes, re-running `pas analyze` changes the numbers. That is intended, and the README states the SLO used.
- **Failures are counted, not dropped.** Failed requests count as SLO violations in attainment and as their give-up time in the TTFT tail and the CDF. Without this, overloaded settings (1 replica) would show a misleadingly good p99. The give-up time is a lower bound, so the true tail is at least as bad as shown.
- **The machine adjustment is shown, not applied silently.** Between sessions this laptop's throughput varies by ~30% (NOTES.md, Stage 3), and the SLO's idle TTFTs come from one particular session. The adjusted attainment is a correction under an assumption (all latencies scale with the measured throughput ratio), so both versions are reported. If they disagree about a conclusion, the conclusion is not robust.
- **Spread before means.** Runs are grouped by replica count, but the spread between repeated runs (the ABBA passes) is kept and each run is drawn as its own dot. A difference between settings smaller than the spread within a setting is noise.
- **Charts are readable without color.** One y-axis per chart; one color where the x axis or text labels already identify the points; a legend (no direct labels, since the curves cross) for the CDF; two palette colors are below 3:1 contrast on the background, so identity never depends on color alone, and the README table holds every value as text. (The palette comment mentions direct labels for the low-contrast slots; in practice the CDF uses a legend.)
- **Known limits.** At most four replica counts get a CDF curve (one per palette color); the group means treat a missing cost or p95 as 0; `_attainment` duplicates the rule in `SloModel.judge` (because `judge` can't scale the limit), so a change to the SLO rule must be made in both. For the later scale-down work (Stage 5 onward), an autoscaler's run will need its own cost (replica-seconds integrated over the changing replica count, already computed by the replayer for static runs as replicas x span) to be placed on the cost-vs-SLO chart next to the static baselines.
