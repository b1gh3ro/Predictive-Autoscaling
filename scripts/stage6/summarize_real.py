"""Table and chart for the real-cluster comparison (scripts/stage6/compare_real.py).

Usage:  uv run python scripts/stage6/summarize_real.py results/*_replay_stage6
Writes docs/figures/real/: runs.json, summary.md and replicas.png (pods held over time, first run of each policy).
"""

import json
import sys
from pathlib import Path

import yaml

from pas.analysis import INK, INK_2, SURFACE, _style
from pas.config import REPO_ROOT
from pas.sim.report import COLORS

ROLE = {"keda": "keda", "predictive": "ours", "ewma_ucb": "ewma", "hpa_cpu": "cpu"}   # policy -> chart role (its color)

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

import matplotlib   # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt   # noqa: E402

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
