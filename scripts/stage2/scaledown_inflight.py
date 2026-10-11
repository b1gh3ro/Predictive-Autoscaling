"""What happens to in-flight requests when the Deployment scales down?

Starts 6 long requests spread over the pods, scales 3 -> 1 while they run,
prints what Prometheus reports during the drain (pods holding resources vs
Deployment status), then which requests completed or broke.
Reproduces the Stage 2 "scale-down aborts / drains" finding in NOTES.md.

Usage (cluster up):
  uv run python scripts/stage2/scaledown_inflight.py
Compare with abort:  uv run pas cluster up --set request_action.policy=abort   (then rerun)
"""

import asyncio
import time

from pas.backends import get_backend
from pas.client import no_reuse_client, stream_completion
from pas.config import load_config, server_url
from pas.deploy.cluster import scale, wait_for_scrape_targets, wait_rollout
from pas.prom import Prometheus, namespace_selector

N, TOKENS = 6, 400
START, END = 3, 1        # replicas before / after the scale-down
SCALE_AT_S = 4           # seconds after the requests start


async def main() -> None:
    cfg = load_config()
    backend = get_backend(cfg)
    prom = Prometheus(cfg)
    sel = namespace_selector(cfg)
    url = server_url(cfg, "cluster")

    print(f"scaling to {START} replicas and waiting until all are ready and scraped")
    scale(cfg, START)
    wait_rollout(cfg)
    wait_for_scrape_targets(cfg)

    t0 = time.perf_counter()
    async with no_reuse_client() as client:   # new connection per request: spread over the pods
        tasks = [asyncio.create_task(stream_completion(client, url, backend, f"Request {i}: a long story.", TOKENS))
                 for i in range(N)]
        await asyncio.sleep(SCALE_AT_S)
        print(f"t={time.perf_counter() - t0:.1f}s scaling {START} -> {END} with {N} requests in flight "
              f"(request_action={cfg.request_action.policy})")
        scale(cfg, END)
        for _ in range(3):
            await asyncio.sleep(3)
            print(f"t={time.perf_counter() - t0:.0f}s"
                  f"  holding resources={prom.query_scalar(f'sum(kube_pod_status_scheduled{{{sel},condition=\"true\"}})')}"
                  f"  draining={prom.query_scalar(f'count(kube_pod_deletion_timestamp{{{sel}}}) or vector(0)')}"
                  f"  deployment status.replicas={prom.query_scalar(f'kube_deployment_status_replicas{{{sel}}}')}")
        results = await asyncio.gather(*tasks)

    for i, r in enumerate(results):
        if r.ok and r.completion_tokens == TOKENS:
            print(f"  req {i}: COMPLETED {TOKENS} tokens, e2e {r.e2e_s:.1f}s")
        else:
            print(f"  req {i}: BROKEN after {len(r.chunk_times_s)}/{TOKENS} tokens, e2e {r.e2e_s or 0:.1f}s, "
                  f"err={r.error}")

asyncio.run(main())
