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

from pas.config import load_config
from pas.deploy.ops import measurement_session
from pas.replay import replay

SETS = ["experiment.name=stage6", "backend.params.threads=2", "hardware.cpus_per_replica=2",
        "cluster.emulated_startup_delay_s=50", "trace.rate_scale=0.2", "trace.max_input_tokens=512",
        "trace.max_output_tokens=256", "slo.tpot_ms=150"]
ORDER = ["keda", "predictive", "predictive", "keda"]

with measurement_session():
    for i, policy in enumerate(ORDER, 1):
        print(f"\n=== [{i}/{len(ORDER)}] replay under policy {policy} ===")
        replay(load_config(sets=[*SETS, f"autoscaler.policy={policy}"]), "cluster", check=True)
