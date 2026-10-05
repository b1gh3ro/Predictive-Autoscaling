"""Send N concurrent requests through the Service and show how they spread over pods.

Each request uses a fresh connection, so kube-proxy picks a pod per request.
Afterwards, per-pod generated-token counters are read from Prometheus.
Reproduces the Stage 2 findings in NOTES.md (uneven 3/3/6 spread; TPOT vs
concurrency when run against a single pod).

Usage (cluster up):  uv run python scripts/stage2/load_spread.py [N]
"""
import asyncio, json, sys, time, urllib.parse, urllib.request
import httpx
from pas.config import load_config
from pas.backends import get_backend
from pas.client import stream_completion

N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
PROM = "http://localhost:9090/api/v1/query?"
Q = 'sum by (pod) (llamacpp:tokens_predicted_total{namespace="llm"})'


def per_pod():
    r = json.load(urllib.request.urlopen(PROM + urllib.parse.urlencode({"query": Q})))
    return {x["metric"]["pod"]: float(x["value"][1]) for x in r["data"]["result"]}


async def one(backend, i):
    # A fresh client = a fresh TCP connection, so kube-proxy picks a pod each time.
    async with httpx.AsyncClient(timeout=300) as c:
        return await stream_completion(c, "http://localhost:8000", backend, f"Request {i}: tell me a story.", 64)


async def main():
    cfg = load_config()
    b = get_backend(cfg)
    before = per_pod()
    t = time.perf_counter()
    res = await asyncio.gather(*(one(b, i) for i in range(N)))
    wall = time.perf_counter() - t
    ok = [r for r in res if r.ok]
    print(f"{len(ok)}/{N} ok in {wall:.1f}s; TTFT p50={sorted(r.ttft_s for r in ok)[len(ok)//2]*1000:.0f}ms "
          f"max={max(r.ttft_s for r in ok)*1000:.0f}ms; TPOT p50={sorted(r.tpot_s for r in ok)[len(ok)//2]*1000:.1f}ms")
    await asyncio.sleep(12)   # wait for >=2 scrapes
    after = per_pod()
    for p in sorted(after):
        d = after[p] - before.get(p, 0)
        print(f"  {p}: +{d:.0f} tokens = {d/64:.0f} requests")

asyncio.run(main())
