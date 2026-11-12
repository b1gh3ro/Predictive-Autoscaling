"""Compare finished replays: one row per run, a summary per setting, and charts.

`pas analyze <results folders...>` reads the replay folders written by
`pas replay` (requests.jsonl, summary.json, session_check.json, config.yaml)
and recomputes everything from the per-request records, so the numbers never
depend on what a replay happened to print.

Two corrections it makes visible instead of hiding:

  Failed requests in the latency tail.  TTFT percentiles over successful
      requests look best exactly when overload is worst (timed-out requests
      vanish). Here a failed request counts with the time it was given up at,
      a lower bound on its TTFT.
  Machine speed.  The SLO's TTFT limits come from the capacity profile,
      measured on another day. If the session check says the machine now runs
      at 125% of the profile's speed, "5x the idle TTFT" must shrink by the
      same factor (1/1.25: 20% lower limits) to mean the same thing.
      Attainment is reported both as measured and with TTFT limits divided by
      the session ratio (the TPOT limit is a fixed number and not scaled).

Each run is judged against the SLO saved with it (slo.json), so a later
profile or config change never silently re-judges old runs.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

import yaml

from pas.config import Config
from pas.loadgen import ttft_or_giveup
from pas.replay import replay_summary
from pas.slo import SloModel
from pas.util import PasError

# Reference categorical palette (validated: CVD-safe on a light surface; the two
# low-contrast slots get direct labels and the runs table carries every value).
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e6e5e1"


def load_run(path: Path) -> dict:
    """One replay folder -> its config, summary, SLO, session check and per-request records."""
    if not (path / "requests.jsonl").exists():
        raise PasError(f"{path} is not a replay results folder (no requests.jsonl)")
    session = path / "session_check.json"
    if json.loads((path / "summary.json").read_text()).get("replicas") is None:
        raise PasError(f"{path} is an autoscaled replay: `pas analyze` compares fixed replica counts; "
                       "use scripts/stage6/summarize_real.py")
    return {
        "name": path.name,
        "config": yaml.safe_load((path / "config.yaml").read_text()),
        "summary": json.loads((path / "summary.json").read_text()),
        "slo": SloModel.from_description(json.loads((path / "slo.json").read_text())),
        "session": json.loads(session.read_text()) if session.exists() else None,
        "records": [json.loads(line) for line in (path / "requests.jsonl").read_text().splitlines()],
    }


def _attainment(records: list[dict], slo: SloModel, ttft_scale: float = 1.0) -> float:
    """Fraction of all requests meeting the SLO, with TTFT limits multiplied by ttft_scale."""
    if not records:
        return math.nan
    return sum(slo.judge(r["input_tokens"], r["ttft_s"], r["tpot_s"], completed=r["ok"],
                         ttft_scale=ttft_scale)["slo_ok"] for r in records) / len(records)


def run_row(run: dict, max_lag_s: float) -> dict:
    """The numbers that describe one replay, recomputed from its per-request records with the
    same replay_summary the replayer uses (summaries saved by older code may lack fields)."""
    recs, slo = run["records"], run["slo"]
    s = replay_summary(recs, run["summary"]["replicas"], max_lag_s)
    ttft_all = s["ttft_incl_failures_s"]
    tpot = s["tpot_s"]
    ratio = run["session"]["ratio"] if run["session"] else None
    pods = s["requests_per_pod"]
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
        "replica_seconds": s["replica_seconds"],
        "goodput_req_per_s": s["goodput_req_per_s"],
        # Placement balance: the busiest pod's requests / an even share (1.0 = perfectly even).
        # Against an even share, not the least-busy pod: a pod that served nothing doesn't
        # appear in requests_per_pod at all, and must still count as imbalance.
        "pod_imbalance": max(pods.values()) / (sum(pods.values()) / s["replicas"]) if pods else None,
        "lag_p95_s": s["lag_s"].get("p95"),
        "generator_lagging": s["generator_lagging"],
    }


def _mean(values) -> float | None:
    """Mean of the values that exist (None = not measured, e.g. no session check); None if none do."""
    vals = [v for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]
    return sum(vals) / len(vals) if vals else None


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
            "slo_attainment_mean": _mean(att),
            "slo_attainment_spread": max(att) - min(att),   # e.g. the two ABBA passes
            "slo_attainment_machine_adjusted_mean": _mean(r["slo_attainment_machine_adjusted"] for r in rs),
            "machine_ratio_mean": _mean(r["machine_ratio"] for r in rs),
            "replica_seconds_mean": _mean(r["replica_seconds"] for r in rs),
            "ttft_p95_s_mean": _mean(r["ttft_p95_s"] for r in rs),
            "timeouts_total": sum(r["timeouts"] for r in rs),
        })
    return out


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


def plot(runs: list[dict], rows: list[dict], out_dir: Path) -> list[Path]:
    """Three PNG charts. Light mode only: they go into the lab notebook and the repo."""
    import matplotlib

    matplotlib.use("Agg")   # draw to files, no window
    import matplotlib.pyplot as plt

    paths = []
    counts = sorted({r["replicas"] for r in rows})

    def new_chart():
        return plt.subplots(figsize=(6, 3.6), facecolor=SURFACE)

    def save(fig, name: str) -> None:
        fig.tight_layout()
        paths.append(out_dir / name)
        fig.savefig(paths[-1], dpi=150)
        plt.close(fig)

    # 1. SLO attainment per replica count, one dot per run.
    fig, ax = new_chart()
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
    save(fig, "slo_attainment.png")

    # 2. Cost vs SLO attainment: what each replica count buys.
    fig, ax = new_chart()
    for r in rows:
        ax.scatter(r["replica_seconds"], 100 * r["slo_attainment"], s=64, color=SERIES[0], zorder=3,
                   edgecolors=SURFACE, linewidths=2)
    for g in by_setting(rows):   # one label per replica count (its runs overlap), at their mean
        ax.annotate(f"{g['replicas']}", (g["replica_seconds_mean"], 100 * g["slo_attainment_mean"]),
                    textcoords="offset points", xytext=(8, -3), color=INK, fontsize=9)
    ax.set_ylim(0, 105)
    _style(ax, "Cost vs SLO attainment (labels: replicas)", "cost (replica-seconds)", "requests meeting the SLO (%)")
    save(fig, "cost_vs_slo.png")

    # 3. TTFT distribution per replica count, failures counted at their give-up time.
    # One color per replica count; the palette has 4, and a 5th hue would not be
    # distinguishable, so further counts are left out of this chart (with a warning).
    if len(counts) > len(SERIES):
        print(f"note: TTFT chart shows the first {len(SERIES)} replica counts only; the table has all")
    fig, ax = new_chart()
    for i, n in enumerate(counts[:len(SERIES)]):
        vals = sorted(v for run in runs if run["summary"]["replicas"] == n
                      for v in map(ttft_or_giveup, run["records"]) if v is not None)
        if not vals:
            continue
        ys = [(k + 1) / len(vals) for k in range(len(vals))]
        # Identity comes from the legend (curves often cross near the middle, where direct labels collide).
        ax.step(vals, ys, where="post", color=SERIES[i], linewidth=2, label=f"{n} replica{'s' * (n > 1)}")
    ax.set_xscale("log")
    ax.set_ylim(0, 1.02)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9, loc="upper left")   # curves crowd the lower right
    _style(ax, "Time to first token (failures at give-up time)", "TTFT (s, log scale)", "fraction of requests")
    save(fig, "ttft_cdf.png")
    return paths


def _fmt(v, pct: bool = False) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "-"
    if pct:
        return f"{100 * v:.1f}%"
    return f"{v:.3g}" if isinstance(v, float) else str(v)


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


def analyze(cfg: Config, paths: list[Path]) -> Path:
    """`pas analyze`: tables and charts for the given replay folders."""
    from pas.results import RunDir

    if not paths:
        raise PasError("give one or more replay results folders, e.g. results/*_replay_stage4")
    runs = [load_run(p) for p in sorted(paths)]
    rows = [run_row(r, cfg.experiment.max_generator_lag_s) for r in runs]
    groups = by_setting(rows)
    out = RunDir(cfg, "analysis")
    out.write_json("runs.json", rows)
    out.write_json("by_replicas.json", groups)
    charts = plot(runs, rows, out.path)
    slos = {json.dumps(r["slo"].describe(), sort_keys=True) for r in runs}
    if len(slos) > 1:
        print(f"note: these runs were judged against {len(slos)} different SLOs (see each run's slo.json)")
    (out.path / "README.md").write_text(
        f"# Analysis of {len(runs)} replays\n\nSLO: {'; '.join(sorted(slos))}\n\n"
        + table(rows) + "\n\n" + "\n".join(f"![{c.stem}]({c.name})" for c in charts) + "\n")
    print(table(rows))
    print(f"\nresults -> {out.path}")
    return out.path
