"""The real cluster: run a policy against real model servers on Kubernetes.

`python -m autoscaler demo` replays a few minutes of the trace against the llama.cpp
servers of the local Kubernetes cluster while a policy scales them:

  predictive, ewma_ucb   OUR controller. The same policy object as in the simulator; here its
                         answer is applied with `kubectl scale` on the model servers' Deployment,
                         the very number Kubernetes' own autoscaler would set.
  keda                   Kubernetes' own autoscaler (a KEDA ScaledObject is created for the run),
                         for comparison. Our code then only watches.

Where the load figures come from. The forecaster needs four counters: requests arrived,
their prompt tokens, requests completed, their output tokens. A production system reads
them from its API gateway or from the model server. llama.cpp exports no request counter,
so here the load generator, which stands where a gateway would, counts them, and the
controller reads them once per control period, as it would read a scrape.

This is a demonstration that the controller works on real Kubernetes. It cannot show the
savings of the simulated benchmark: the replicas of a laptop cluster share one CPU.
"""

from __future__ import annotations

import asyncio
import json
import random
import subprocess
import threading
import time

import httpx

from autoscaler.policies import Observation, build_policy
from autoscaler.settings import ROOT
from autoscaler.simulator import ttft_limit_s
from autoscaler.trace import load_window

WORDS = ("time year people way day thing life child world school state family group country problem hand part "  # noqa: SIM905  (a word list is easier to read this way)
         "place case week company system program question work number night point home water room area money "
         "story fact month lot right study book eye job word business issue side kind head house service friend "
         "power hour game line end member law car city community name team minute idea body information").split()
OWN_POLICIES = ("predictive", "ewma_ucb")       # run by our controller; keda is run by Kubernetes


# ---------------------------------------------------------------- talking to Kubernetes

def kubectl(cfg, *args: str, stdin: str | None = None) -> str:
    """Run kubectl against the demo cluster only (the context is always passed explicitly)."""
    cmd = ["kubectl", "--context", cfg.cluster.context, "-n", cfg.cluster.namespace, *args]
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True, check=True).stdout


def scale(cfg, replicas: int) -> None:
    kubectl(cfg, "scale", f"deployment/{cfg.cluster.deployment}", f"--replicas={replicas}")


def pods(cfg) -> dict[str, int]:
    """How many model-server pods are starting, serving and draining right now."""
    items = json.loads(kubectl(cfg, "get", "pods", "-l", f"app={cfg.cluster.deployment}", "-o", "json"))["items"]
    count = {"starting": 0, "serving": 0, "draining": 0}
    for pod in items:
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in pod.get("status", {}).get("conditions", []))
        phase = "draining" if "deletionTimestamp" in pod["metadata"] else "serving" if ready else "starting"
        count[phase] += 1
    return count


def keda_object(cfg) -> dict:
    """The KEDA ScaledObject: Kubernetes' autoscaler fed with requests running + queued, read from Prometheus."""
    p, c = cfg.policy.keda, cfg.cluster
    return {
        "apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
        "metadata": {"name": c.deployment, "namespace": c.namespace},
        "spec": {
            "scaleTargetRef": {"name": c.deployment},
            "minReplicaCount": cfg.fleet.min_replicas, "maxReplicaCount": c.max_replicas,
            "advanced": {"horizontalPodAutoscalerConfig": {"behavior": {
                "scaleDown": {"stabilizationWindowSeconds": p.scale_down_window_s}}}},
            "triggers": [{"type": "prometheus", "metricType": "AverageValue", "metadata": {
                "serverAddress": c.prometheus,
                "query": f'sum(llamacpp:requests_processing{{namespace="{c.namespace}"}}) '
                         f'+ sum(llamacpp:requests_deferred{{namespace="{c.namespace}"}})',
                "threshold": f"{p.target_per_replica:g}"}}],
        },
    }


# ---------------------------------------------------------------- the load generator

class Counters:
    """The four request counters, updated as requests leave and return (see the module docstring)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.values = {"requests": 0, "prompt_tokens": 0, "completed": 0, "generation_tokens": 0}

    def add(self, **amounts: int) -> None:
        with self.lock:
            for key, amount in amounts.items():
                self.values[key] += amount

    def read(self) -> dict[str, int]:
        with self.lock:
            return dict(self.values)


async def send_one(client: httpx.AsyncClient, cfg, prompt_tokens: int, output_tokens: int, rng: random.Random) -> dict:
    """One streaming request of about `prompt_tokens` prompt tokens and exactly `output_tokens`
    output tokens (ignore_eos makes the server keep generating to that length). Returns its timing."""
    body = {"model": cfg.cluster.model, "prompt": " ".join(rng.choice(WORDS) for _ in range(prompt_tokens)),
            "max_tokens": output_tokens, "temperature": 0.0, "stream": True,
            "stream_options": {"include_usage": True}, "ignore_eos": True}
    start, token_times, usage = time.perf_counter(), [], {}
    try:
        async with client.stream("POST", cfg.cluster.url + "/v1/completions", json=body) as response:
            if response.status_code != 200:
                return {"ok": False}
            async for line in response.aiter_lines():
                if not line.startswith("data:") or line[5:].strip() == "[DONE]":
                    continue
                chunk = json.loads(line[5:])
                if chunk.get("choices") and chunk["choices"][0].get("text"):
                    token_times.append(time.perf_counter() - start)
                usage = chunk.get("usage") or usage
    except (httpx.HTTPError, ValueError):
        return {"ok": False}
    if not token_times:
        return {"ok": False}
    n = usage.get("completion_tokens", len(token_times))
    return {"ok": True, "ttft_s": token_times[0], "prompt_tokens": usage.get("prompt_tokens", prompt_tokens),
            "tpot_s": (token_times[-1] - token_times[0]) / (n - 1) if n > 1 else None}


async def send_trace(cfg, workload, counters: Counters) -> list[dict]:
    """Send every request of the workload at its recorded time, whatever the servers are doing."""
    rng = random.Random(cfg.seed)
    results: list[dict] = []
    start = time.monotonic()

    async def one(i: int) -> None:
        n_in, n_out = int(workload.input_tokens[i]), int(workload.output_tokens[i])
        counters.add(requests=1, prompt_tokens=n_in)
        result = await send_one(client, cfg, n_in, n_out, rng)
        counters.add(completed=1, generation_tokens=n_out)
        results.append(result)

    # A new connection per request: Kubernetes picks a pod per connection, so this spreads the load.
    limits = httpx.Limits(max_keepalive_connections=0)
    async with httpx.AsyncClient(timeout=httpx.Timeout(cfg.cluster.request_timeout_s, connect=5), limits=limits) as client:
        tasks = []
        for i in range(len(workload)):
            await asyncio.sleep(max(0.0, start + workload.t[i] - time.monotonic()))
            tasks.append(asyncio.create_task(one(i)))
        await asyncio.gather(*tasks)
    return results


# ---------------------------------------------------------------- the controller and the demo

def demo(cfg, minutes: float, load: float) -> None:
    c = cfg.cluster
    name = cfg.policy.name
    if name not in (*OWN_POLICIES, "keda"):
        raise SystemExit(f"the demo runs predictive, ewma_ucb or keda (not {name!r})")
    policy = build_policy(cfg) if name in OWN_POLICIES else None
    if policy and policy.period_s != cfg.metrics.scrape_interval_s:
        raise SystemExit("on the cluster the control period must equal metrics.scrape_interval_s")
    # Shorter requests than in the benchmark, so a few minutes hold enough of them.
    cfg.trace.max_input_tokens, cfg.trace.max_output_tokens = c.demo_max_input_tokens, c.demo_max_output_tokens
    workload = load_window(cfg, c.demo_window_start_s, minutes * 60, keep_fraction=load)
    print(f"REAL CLUSTER demo: policy {name}, {len(workload)} requests over {minutes:g} min "
          f"({len(workload) / (minutes * 60):.2f} per second) -> {c.url}")

    kubectl(cfg, "delete", "scaledobjects", "--all", "--ignore-not-found")      # only one thing may scale
    scale(cfg, cfg.fleet.min_replicas)
    kubectl(cfg, "rollout", "status", f"deployment/{c.deployment}", "--timeout=180s")
    if name == "keda":
        kubectl(cfg, "apply", "-f", "-", stdin=json.dumps(keda_object(cfg)))

    counters, samples, stop = Counters(), [], threading.Event()
    started = time.monotonic()

    def control_loop() -> None:
        """Every control period: look, decide, act, and print one line."""
        desired = cfg.fleet.min_replicas
        print(f"{'time':>6} {'in system':>10} {'forecast':>9} {'wanted':>7}   pods")
        while not stop.is_set():
            tick = time.monotonic()
            now, seen, state = tick - started, counters.read(), pods(cfg)
            in_system = seen["requests"] - seen["completed"]
            forecast = ""
            if policy:
                obs = Observation(now_s=now, scrape_s=now, replicas=state["starting"] + state["serving"],
                                  in_system=in_system, counters=seen)
                wanted = min(max(policy.desired_replicas(obs), cfg.fleet.min_replicas), c.max_replicas)
                if wanted != desired:
                    try:
                        scale(cfg, wanted)
                        desired = wanted
                    except subprocess.CalledProcessError as e:      # say so and try again next period
                        print(f"  could not scale to {wanted}: {e.stderr.strip()}")
                if name == "predictive":
                    forecast = f"{policy.forecaster.prediction:.1f}"
            samples.append({"t": now, "in_system": in_system, "desired": desired if policy else None, **state})
            print(f"{now:6.0f} {in_system:10d} {forecast:>9} {desired if policy else '(keda)':>7}   "
                  f"{state['serving']} serving, {state['starting']} starting, {state['draining']} draining", flush=True)
            stop.wait(max(0.0, cfg.metrics.scrape_interval_s - (time.monotonic() - tick)))

    thread = threading.Thread(target=control_loop, daemon=True)
    thread.start()
    try:
        results = asyncio.run(send_trace(cfg, workload, counters))
        print("all requests answered; watching the scale-down for a minute ...")
        time.sleep(60 if policy else 90)
    finally:
        stop.set()
        thread.join()
        kubectl(cfg, "delete", "scaledobjects", "--all", "--ignore-not-found")
        scale(cfg, cfg.fleet.min_replicas)

    ok = [r for r in results if r["ok"]]
    in_slo = sum(r["ttft_s"] <= ttft_limit_s(cfg, r["prompt_tokens"])
                 and (r["tpot_s"] is None or r["tpot_s"] <= cfg.slo.tpot_ms / 1000) for r in ok)
    span = samples[-1]["t"] - samples[0]["t"]
    held = sum((s["starting"] + s["serving"] + s["draining"]) * cfg.metrics.scrape_interval_s for s in samples[:-1])
    print(f"\nrequests completed   {len(ok)}/{len(results)}")
    print(f"within the SLO       {in_slo}/{len(results)}")
    print(f"replicas held        {held / span:.2f} on average, {max(s['starting'] + s['serving'] + s['draining'] for s in samples)} at most")
    out = ROOT / "results" / f"demo_{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"policy": name, "minutes": minutes, "load": load, "requests": len(results),
                               "completed": len(ok), "in_slo": in_slo, "mean_replicas": held / span,
                               "samples": samples}, indent=1) + "\n")
    print(f"timeline -> {out}")
