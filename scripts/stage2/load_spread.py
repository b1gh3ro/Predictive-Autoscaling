"""Send N concurrent requests through the Service and show how they spread over pods.

Each request uses a fresh connection, so kube-proxy picks a pod per request.
Afterwards, per-pod generated-token counters are read from Prometheus.
Reproduces the Stage 2 findings in NOTES.md (uneven 3/3/6 spread; TPOT vs
concurrency when run against a single pod).

Uses the replicas as they are (scale by hand first, e.g. to 3) and changes
nothing in the cluster, so unlike the other scripts it needs no cleanup.

Usage (cluster up):  uv run python scripts/stage2/load_spread.py [N]
"""

import asyncio
import statistics
import sys
import time

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.prom import Prometheus, namespace_selector
from pas.results import require_ac_power

N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
TOKENS = 64


async def main() -> None:
    cfg = load_config()
    require_ac_power(cfg)   # its TTFT/TPOT numbers are findings (NOTES.md, Stage 2)
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    gen = backend.metric_map[Metric.GENERATION_TOKENS_TOTAL]
    per_pod = f"sum by (pod) ({gen}{{{namespace_selector(cfg)}}})"
    url = server_url(cfg, "cluster")

    # Wait out any earlier activity first, or tokens from a previous test
    # would be counted as this test's (Prometheus values lag by a scrape).
    await asyncio.sleep(prom.settle_s)
    before = prom.query_by(per_pod, "pod")
    t0 = time.perf_counter()
    async with no_reuse_client(cfg.experiment.request_timeout_s) as client:   # new connection per request: the Service picks a pod for each
        res = await asyncio.gather(*(stream_completion(client, url, backend, f"Request {i}: tell me a story.", TOKENS)
                                     for i in range(N)))
    wall = time.perf_counter() - t0
    ok = [r for r in res if r.ok]
    if not ok:
        sys.exit(f"all {N} requests failed: {res[0].error}")
    print(f"{len(ok)}/{N} ok in {wall:.1f}s; "
          f"TTFT p50={statistics.median(r.ttft_s for r in ok) * 1000:.0f}ms max={max(r.ttft_s for r in ok) * 1000:.0f}ms; "
          f"TPOT p50={statistics.median(r.tpot_s for r in ok) * 1000:.1f}ms")

    await asyncio.sleep(prom.settle_s)   # let Prometheus scrape the final counters
    after = prom.query_by(per_pod, "pod")
    for pod in sorted(after):
        d = after[pod] - before.get(pod, 0)
        print(f"  {pod}: +{d:.0f} tokens = {d / TOKENS:.0f} requests")


asyncio.run(main())
