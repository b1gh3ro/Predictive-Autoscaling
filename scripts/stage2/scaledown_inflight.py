"""What happens to in-flight requests when the Deployment scales down?

Starts 6 long requests spread over the pods, scales 3 -> 1 while they run,
prints what Prometheus reports during the drain (pods holding resources vs
Deployment status), then which requests completed or broke.
Reproduces the Stage 2 "scale-down aborts / drains" finding in NOTES.md.

Usage (cluster up, deployment scaled to 3 and all pods scraped):
  kubectl --context kind-pas -n llm scale deployment/llm-server --replicas=3
  uv run python scripts/stage2/scaledown_inflight.py
Compare with abort:  uv run pas cluster up --set request_action.policy=abort   (then rerun)
"""
import asyncio, json, subprocess, sys, time, urllib.parse, urllib.request
import httpx
from pas.config import load_config
from pas.backends import get_backend
from pas.client import stream_completion

N, TOKENS = 6, 400
K = ["kubectl", "--context", "kind-pas", "-n", "llm"]


async def one(b, i):
    async with httpx.AsyncClient(timeout=300) as c:
        return await stream_completion(c, "http://localhost:8000", b, f"Request {i}: a long story.", TOKENS)


async def main():
    b = get_backend(load_config())
    t0 = time.perf_counter()
    tasks = [asyncio.create_task(one(b, i)) for i in range(N)]
    await asyncio.sleep(4)
    print(f"t={time.perf_counter()-t0:.1f}s scaling 3 -> 1 with {N} requests in flight")
    subprocess.run(K + ["scale", "deployment/llm-server", "--replicas=1"], check=True, capture_output=True)
    def q(e):
        r = json.load(urllib.request.urlopen("http://localhost:9090/api/v1/query?" + urllib.parse.urlencode({"query": e})))
        return [x["value"][1] for x in r["data"]["result"]]
    for _ in range(3):
        await asyncio.sleep(3)
        print(f"t={time.perf_counter()-t0:.0f}s  holding resources={q('sum(kube_pod_status_scheduled{namespace=\"llm\",condition=\"true\"})')} "
              f"draining={q('count(kube_pod_deletion_timestamp{namespace=\"llm\"}) or vector(0)')} "
              f"deployment status.replicas={q('kube_deployment_status_replicas{namespace=\"llm\"}')}")
    res = await asyncio.gather(*tasks)
    for i, r in enumerate(res):
        got = len(r.chunk_times_s)
        if r.ok and r.completion_tokens == TOKENS:
            print(f"  req {i}: COMPLETED {TOKENS} tokens, e2e {r.e2e_s:.1f}s")
        else:
            print(f"  req {i}: BROKEN after {got}/{TOKENS} tokens, e2e {r.e2e_s or 0:.1f}s, "
                  f"ok={r.ok} finish={r.finish_reason} err={r.error}")

asyncio.run(main())
