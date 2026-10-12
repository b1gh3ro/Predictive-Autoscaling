"""Server-side view of finished replays: CPU used per pod and tokens the servers processed.

The replayer measures on the client side. This script asks Prometheus what the
servers themselves did during each replay, which answers two questions the
client can't (NOTES.md, Stage 4 results):
  - Did more replicas use more CPU? (average cores per pod over the replay)
  - How much work went to requests whose client gave up? (server token counters
    vs the tokens of successful requests)

Prometheus keeps data for 3 days (`retention` in deploy/monitoring.py), so run
this soon after a measurement. Writes server_side.json into each replay folder
and prints one line per replay.

Usage (cluster up):  uv run python scripts/stage4/server_side.py results/*_replay_stage4
"""

import json
import sys
from pathlib import Path

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import load_config
from pas.deploy.manifests import SERVER_CONTAINER
from pas.prom import Prometheus, namespace_selector

cfg = load_config()
prom = Prometheus(cfg)
sel = namespace_selector(cfg)
m = get_backend(cfg).metric_map
gen, prompt = m[Metric.GENERATION_TOKENS_TOTAL], m[Metric.PROMPT_TOKENS_TOTAL]

for folder in map(Path, sys.argv[1:]):
    recs = [json.loads(line) for line in (folder / "requests.jsonl").read_text().splitlines()]
    ok = [r for r in recs if r["ok"]]
    # The replay's span in wall-clock time (Prometheus' clock): first send to last end.
    start = min(r["sent_at"] for r in recs)
    end = max(r["sent_at"] + (r["e2e_s"] or 0) for r in recs)
    span = f"{round(end - start)}s"
    at = end + 2 * cfg.cluster.scrape_interval_s   # let the last scrapes land
    cores = prom.query_by(f'sum by (pod) (increase(container_cpu_usage_seconds_total{{{sel},container="{SERVER_CONTAINER}"}}[{span}]))',
                          "pod", at)
    out = {
        "span_s": end - start,
        "cpu_cores_per_pod": {p: v / (end - start) for p, v in sorted(cores.items())},   # average over the replay
        "server_generated_tokens": prom.query_scalar(f"sum(increase({gen}{{{sel}}}[{span}]))", at),
        "server_prompt_tokens": prom.query_scalar(f"sum(increase({prompt}{{{sel}}}[{span}]))", at),
        "client_received_tokens": sum(r["completion_tokens"] for r in ok),
        "client_ok_prompt_tokens": sum(r["prompt_tokens"] for r in ok),
        "queries_evaluated_at": at,
    }
    (folder / "server_side.json").write_text(json.dumps(out, indent=2) + "\n")
    cpu = out["cpu_cores_per_pod"]
    print(f"{folder.name}: {len(cpu)} pod(s), {sum(cpu.values()):.2f} cores total "
          f"({', '.join(f'{v:.2f}' for v in cpu.values())}); generated {out['server_generated_tokens']:.0f} "
          f"(client got {out['client_received_tokens']}); prompt {out['server_prompt_tokens']:.0f} "
          f"(of successful requests {out['client_ok_prompt_tokens']})")
