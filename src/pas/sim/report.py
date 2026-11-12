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

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from pas.analysis import GRID, INK, INK_2, SERIES, SURFACE, _style
from pas.util import PasError

LEVELS = (0.97, 0.98, 0.99)   # SLO attainment levels at which costs are compared
ORACLE = "oracle"
# Role of a family in the charts -> its color, the same in every chart.
COLORS = {"keda": SERIES[0], "ours": SERIES[1], "ewma": SERIES[2], "cpu": SERIES[3], "ours_rate": SERIES[2]}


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


def cost_at(front: list[dict], level: float) -> float | None:
    """Replica-hours the frontier needs for `level` attainment (interpolated); None if it never gets there."""
    if front and level <= front[0]["slo_attainment"]:
        return front[0]["replica_hours"]      # its cheapest point already attains the level
    for a, b in zip(front, front[1:], strict=False):
        if a["slo_attainment"] <= level <= b["slo_attainment"]:
            share = (level - a["slo_attainment"]) / (b["slo_attainment"] - a["slo_attainment"])
            return a["replica_hours"] + share * (b["replica_hours"] - a["replica_hours"])
    return None


def families(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["family"], []).append(r)
    return out


def equal_slo_table(rows: list[dict]) -> dict[str, dict[str, float | None]]:
    """family -> {attainment level -> replica-hours needed}."""
    return {name: {f"{level:.0%}": cost_at(frontier(fam), level) for level in LEVELS}
            for name, fam in families(rows).items()}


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


def frontier_chart(rows: list[dict], series: list[tuple[str, str]], title: str, path: Path) -> Path:
    """Cost against SLO violations, one frontier per (family name, color) in `series`, plus the oracle in ink."""
    plt = _plt()
    fig, ax = plt.subplots(figsize=(7, 4.2), facecolor=SURFACE)
    fams = families(rows)
    for name, color in [*series, (ORACLE, INK)]:
        front = frontier(fams.get(name, []))
        if not front:
            continue
        x = [100 * (1 - r["slo_attainment"]) for r in front]
        y = [r["replica_hours"] for r in front]
        ax.plot(x, y, color=color, linewidth=2, marker="o", markersize=6, markeredgecolor=SURFACE,
                linestyle="--" if name == ORACLE else "-",
                label=name + (" (perfect forecast: a bound)" if name == ORACLE else ""))
    ax.set_xscale("log")
    ax.set_xlim(0.08, 8)
    ax.set_xticks([0.1, 0.3, 1, 3], ["0.1", "0.3", "1", "3"])
    ax.legend(frameon=False, labelcolor=INK, fontsize=9)
    _style(ax, title, "requests violating the SLO (%, log scale; left is better)", "cost (replica-hours; lower is better)")
    return _save(plt, fig, path)


def nearest(rows: list[dict], family: str, level: float) -> dict:
    """The family's frontier point closest to `level` attainment."""
    return min(frontier(families(rows)[family]), key=lambda r: abs(r["slo_attainment"] - level))


def timeline_chart(bench: Path, picks: list[tuple[str, str, dict]], path: Path, minutes: float = 40) -> Path:
    """Replicas held (starting + serving + draining) around the fortnight's largest surge,
    per picked run: (label, color, benchmark row)."""
    plt = _plt()
    series = [(label, color, np.load(bench / f"timeline_{row['run']:03d}.npz")) for label, color, row in picks]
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


def report(bench: Path, forecast: Path | None, names: dict[str, str]) -> None:
    """`pas report`: print the equal-SLO table; write it and the charts into the benchmark folder.

    `names`: the roles of the families in the charts -> their names in sim.benchmark.
    """
    rows = load_runs(bench)
    md = markdown(rows)
    print("SIMULATED. Replica-hours needed for the same SLO attainment, per policy family:\n\n" + md)
    (bench / "equal_slo.md").write_text(md + "\n")
    (bench / "equal_slo.json").write_text(json.dumps(equal_slo_table(rows), indent=2) + "\n")
    paths = [
        frontier_chart(rows, [(names[k], COLORS[k]) for k in ("keda", "cpu", "ewma", "ours")],
                       "Cost against SLO violations, 14 held-out days (simulated)", bench / "frontier.png"),
        frontier_chart(rows, [(names[k], COLORS[k]) for k in ("ours_rate", "ours")],
                       "What the sequence-length features add (simulated)", bench / "ablation.png"),
        timeline_chart(bench, [(names[k], COLORS[k], nearest(rows, names[k], 0.98)) for k in ("keda", "ours")]
                       + [("oracle", INK, nearest(rows, ORACLE, 0.999))], bench / "timeline.png"),
    ]
    if forecast:
        paths.append(forecast_chart(json.loads((forecast / "report.json").read_text()), bench / "forecast.png"))
    print("\n" + "\n".join(f"chart -> {p}" for p in paths))
