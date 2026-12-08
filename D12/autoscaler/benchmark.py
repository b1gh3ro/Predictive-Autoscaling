"""The benchmark: every policy on the same held-out days of traffic, compared fairly.

"Which policy is better" has a trap: every policy has a knob that buys speed with replicas
(KEDA's target per replica, our forecaster's quantile, ...). Comparing two policies at one
setting each only compares the settings. So each policy family is run across its knob
(`benchmark.families` in config.yaml), which gives each family a CURVE of cost against
requests that met their latency targets. The families are then compared at EQUAL
attainment: how many replica-hours does each need to get 97%, 98%, 99% of requests in time?

Everything here is simulated (simulator.py).
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from autoscaler.policies import build_policy
from autoscaler.settings import ROOT, load_settings, policy_settings
from autoscaler.simulator import Result, Simulation
from autoscaler.trace import load_days

LEVELS = (0.97, 0.98, 0.99)             # the SLO attainment levels at which costs are compared
RESULTS = ROOT / "results"
FIGURES = ROOT / "docs" / "figures"

# One color per policy, the same in every chart (a palette checked for colour-blind safety).
BLUE, ORANGE, GREEN, AMBER, INK = "#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#0b0b0b"
COLORS = {"KEDA": BLUE, "predictive": ORANGE, "EWMA-UCB": GREEN, "CPU HPA": AMBER,
          "predictive (rate only)": GREEN, "oracle": INK}
SURFACE, MUTED, GRID = "#fcfcfb", "#52514e", "#e6e5e1"


# ---------------------------------------------------------------- running simulations

def simulate(cfg) -> Result:
    """The configured policy on the test days. A static fleet starts with all its replicas ready."""
    workload = load_days(cfg, *cfg.forecast.test_days)
    initial = policy_settings(cfg).replicas if cfg.policy.name == "static" else None
    return Simulation(cfg, build_policy(cfg), workload, initial).run()


def summary_line(label: str, s: dict) -> str:
    return (f"{label:50s} in SLO {s['slo_attainment']:7.2%}   {s['replica_hours']:7.1f} replica-hours   "
            f"(mean {s['mean_replicas']:.2f}, peak {s['peak_replicas']})")


def _run_one(job: tuple[list[str], str, str, dict]) -> tuple[dict, dict]:
    """One point of the benchmark, in a worker process."""
    overrides, family, policy, settings = job
    cfg = load_settings([*overrides, f"policy.name={policy}"] + [f"policy.{policy}.{k}={v}" for k, v in settings.items()])
    result = simulate(cfg)
    timeline = {k: v.astype(np.float32 if k == "t" else np.int32) for k, v in result.timeline.items()}
    return {"family": family, "policy": policy, "settings": settings, **result.summary}, timeline


def run_benchmark(cfg, overrides: list[str], out: Path, families=None) -> list[dict]:
    """Run every family across its knob, in parallel; save one row per run to out/runs.jsonl."""
    out.mkdir(parents=True, exist_ok=True)
    jobs = []
    for fam in families or cfg.benchmark.families:
        (knob, values), = vars(fam.vary).items()
        fixed = vars(fam.fixed) if hasattr(fam, "fixed") else {}
        jobs += [(overrides, fam.name, fam.policy, {**fixed, knob: value}) for value in values]
    print(f"SIMULATED benchmark: {len(jobs)} simulations of trace days {cfg.forecast.test_days} -> {out}")
    rows = []
    with ProcessPoolExecutor(cfg.benchmark.workers) as pool:
        for i, (row, timeline) in enumerate(pool.map(_run_one, jobs)):
            rows.append({"run": i, **row})
            np.savez_compressed(out / f"timeline_{i:03d}.npz", **timeline)
            print(summary_line(f"{row['family']}  {row['settings']}", row), flush=True)
    (out / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return rows


def load_runs(folder: Path) -> list[dict]:
    return [json.loads(line) for line in (folder / "runs.jsonl").read_text().splitlines()]


# ---------------------------------------------------------------- cost at equal SLO attainment

def by_family(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["family"], []).append(r)
    return out


def frontier(rows: list[dict]) -> list[dict]:
    """A family's useful points, cheapest first: those that no other point of the family beats
    on both cost and attainment. Along it, more replica-hours always buy more attainment."""
    best, out = -1.0, []
    for r in sorted(rows, key=lambda r: (r["replica_hours"], -r["slo_attainment"])):
        if r["slo_attainment"] > best:
            best = r["slo_attainment"]
            out.append(r)
    return out


def cost_at(front: list[dict], level: float) -> float | None:
    """Replica-hours a family needs for `level` attainment, read off its frontier by a straight
    line between the two neighbouring points. If its cheapest point already attains the level,
    that point's cost. If no point reaches the level: None (never a guess beyond the data)."""
    if front and level <= front[0]["slo_attainment"]:
        return front[0]["replica_hours"]
    for a, b in zip(front, front[1:], strict=False):
        if a["slo_attainment"] <= level <= b["slo_attainment"]:
            share = (level - a["slo_attainment"]) / (b["slo_attainment"] - a["slo_attainment"])
            return a["replica_hours"] + share * (b["replica_hours"] - a["replica_hours"])
    return None


def equal_slo_table(rows: list[dict]) -> dict[str, dict[str, float | None]]:
    """family -> {attainment level -> replica-hours needed}."""
    return {name: {f"{level:.0%}": cost_at(frontier(fam), level) for level in LEVELS}
            for name, fam in by_family(rows).items()}


def markdown_table(rows: list[dict]) -> str:
    lines = ["| policy | " + " | ".join(f"replica-hours for {level:.0%} in SLO" for level in LEVELS) + " | best point reached |",
             "|---|" + "---|" * (len(LEVELS) + 1)]
    for name, costs in equal_slo_table(rows).items():
        best = max(by_family(rows)[name], key=lambda r: r["slo_attainment"])
        cells = [f"{c:.0f}" if c is not None else "not reached" for c in costs.values()]
        lines.append(f"| {name} | " + " | ".join(cells) + f" | {best['slo_attainment']:.2%} at {best['replica_hours']:.0f} h |")
    return "\n".join(lines)


# ---------------------------------------------------------------- charts

def _new_chart(title: str, xlabel: str, ylabel: str):
    import matplotlib

    matplotlib.use("Agg")       # draw to files, no window
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
    ax.set_facecolor(SURFACE)
    ax.set_title(title, loc="left", color=INK, fontsize=11)
    ax.set_xlabel(xlabel, color=MUTED)
    ax.set_ylabel(ylabel, color=MUTED)
    ax.tick_params(colors=MUTED)
    ax.grid(color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    return plt, fig, ax


def _save(plt, fig, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path


# How each policy is named in the charts.
LABELS = {"predictive": "ours (predictive)", "predictive (rate only)": "ours, arrival counts only",
          "oracle": "oracle (perfect forecast)"}


def frontier_chart(rows: list[dict], families: list[str], title: str, path: Path) -> Path:
    """Cost against SLO violations: one curve per family (and the oracle's, dashed)."""
    plt, fig, ax = _new_chart(title, "requests answered too slowly (%; left is better)",
                              "cost (server-hours; lower is better)")
    groups = by_family(rows)
    for name in [*families, "oracle"]:
        if name not in groups:
            continue
        front = frontier(groups[name])
        ax.plot([100 * (1 - r["slo_attainment"]) for r in front], [r["replica_hours"] for r in front],
                color=COLORS[name], linewidth=2, marker="o", markersize=6, markeredgecolor=SURFACE,
                linestyle="--" if name == "oracle" else "-",
                label=LABELS.get(name, name))
    ax.set_xscale("log")
    ax.set_xlim(0.08, 8)
    ax.set_xticks([0.1, 0.3, 1, 3], ["0.1", "0.3", "1", "3"])
    ax.legend(frameon=False, labelcolor=INK, fontsize=9)
    return _save(plt, fig, path)


def nearest(rows: list[dict], family: str, level: float) -> dict:
    """The family's frontier point closest to `level` attainment."""
    return min(frontier(by_family(rows)[family]), key=lambda r: abs(r["slo_attainment"] - level))


def surge_chart(folder: Path, picks: list[dict], path: Path, minutes: float = 40) -> Path:
    """Replicas held around the largest surge of the test days, one line per picked run."""
    plt, fig, ax = _new_chart("Servers running around the biggest burst of the test days (simulated)",
                              "minutes", "servers (including starting and stopping)")
    series = [(row["family"], np.load(folder / f"timeline_{row['run']:03d}.npz")) for row in picks]
    t, load = series[0][1]["t"], series[0][1]["in_system"].astype(float)
    per_minute = int(60 / (t[1] - t[0]))                    # smooth over a minute: find a surge, not a blip
    peak = t[np.argmax(np.convolve(load, np.ones(per_minute) / per_minute, mode="same"))]
    start, stop = peak - 60 * minutes * 0.4, peak + 60 * minutes * 0.6
    for name, z in series:
        shown = (z["t"] >= start) & (z["t"] <= stop)
        held = (z["starting"] + z["serving"] + z["draining"])[shown]
        ax.step((z["t"][shown] - start) / 60, held, where="post", color=COLORS[name], linewidth=2,
                linestyle="--" if name == "oracle" else "-", label=LABELS.get(name, name))
    ax.legend(frameon=False, labelcolor=INK, fontsize=9, loc="upper left")
    return _save(plt, fig, path)


def forecast_chart(report: dict, path: Path) -> Path:
    """Forecast error on the test days, per quantile: "the load stays as now" against the two feature sets."""
    plt, fig, ax = _new_chart("How far off the forecast is, on 14 days it never saw (lower is better)",
                              "how cautious the forecast is (0.9 = high enough 90% of the time)",
                              "forecast error (requests)")
    quantiles = [f"{m['quantile']:g}" for m in report["models"] if m["features"] == "rate"]
    groups = [("no forecast: next minute = now (what KEDA assumes)", GRID, [report["reactive"][q]["pinball"] for q in quantiles]),
              ("our model: arrival counts", GREEN, [m["pinball"] for m in report["models"] if m["features"] == "rate"]),
              ("our model: + question and answer lengths", ORANGE,
               [m["pinball"] for m in report["models"] if m["features"] == "rate_length"])]
    x, width = np.arange(len(quantiles)), 0.26
    for i, (label, color, values) in enumerate(groups):
        ax.bar(x + (i - 1) * width, values, width - 0.03, color=color, label=label,
               edgecolor=MUTED if color == GRID else SURFACE, linewidth=0.6)
    ax.set_xticks(x, quantiles)
    ax.legend(frameon=False, labelcolor=INK, fontsize=9)
    return _save(plt, fig, path)


def write_report(folder: Path = RESULTS / "benchmark") -> None:
    """The equal-SLO table and the charts, from a finished benchmark."""
    rows = load_runs(folder)
    table = markdown_table(rows)
    print("SIMULATED. Replica-hours each policy needs for the same share of requests within their latency targets:\n")
    print(table)
    (RESULTS / "equal_slo.md").write_text(table + "\n")
    (RESULTS / "equal_slo.json").write_text(json.dumps(equal_slo_table(rows), indent=2) + "\n")
    charts = [
        frontier_chart(rows, ["KEDA", "CPU HPA", "EWMA-UCB", "predictive"],
                       "Cost against slow answers over 14 days of real traffic (simulated)", FIGURES / "frontier.png"),
        frontier_chart(rows, ["predictive (rate only)", "predictive"],
                       "What adding question and answer lengths changes (simulated)", FIGURES / "ablation.png"),
        surge_chart(folder, [nearest(rows, "KEDA", 0.98), nearest(rows, "predictive", 0.98),
                             nearest(rows, "oracle", 0.999)], FIGURES / "surge.png"),
    ]
    report = RESULTS / "forecast_report.json"
    if report.exists():
        charts.append(forecast_chart(json.loads(report.read_text()), FIGURES / "forecast.png"))
    print("\n" + "\n".join(f"chart -> {p}" for p in charts))
