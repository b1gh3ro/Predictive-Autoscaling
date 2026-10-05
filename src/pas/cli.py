"""`pas` command-line entry point.

Stage 1 commands:
  pas config        print the fully resolved config (base + overrides)
  pas fetch-model   download the model weights if missing
  pas serve         run one model-server replica in Docker and time its startup
  pas smoke         send one request, print latency and the server's metrics
  pas stop          remove the local replica

Stage 2 commands (local Kubernetes):
  pas cluster up      create the kind cluster, monitoring, and model-server Deployment
  pas cluster status  show nodes, pods and services
  pas cluster render  print all generated Kubernetes YAML (read this to learn)
  pas cluster down    delete the whole cluster

Every command takes `-c FILE` (repeatable override files) and
`--set key.path=value` (repeatable), so it uses the same config system as
experiments.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time

import httpx

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import Config, dump_config, load_config
from pas.metrics import parse_prometheus_text

CONTAINER = "pas-local"


def _base_url(args) -> str:
    return f"http://localhost:{args.host_port}"


def cmd_config(cfg: Config, args) -> int:
    print(dump_config(cfg), end="")
    return 0


def cmd_fetch_model(cfg: Config, args) -> int:
    path = cfg.model.local_path
    if path.exists():
        print(f"already present: {path} ({path.stat().st_size / 1e6:.0f} MB)")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://huggingface.co/{cfg.model.hf_repo}/resolve/main/{cfg.model.file}"
    print(f"downloading {url}")
    tmp = path.with_suffix(".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for block in r.iter_bytes(1 << 20):
                f.write(block)
    tmp.rename(path)   # rename is atomic, so a half-downloaded file never looks complete
    print(f"saved {path}")
    return 0


def cmd_serve(cfg: Config, args) -> int:
    spec = get_backend(cfg).container_spec()
    if not cfg.model.local_path.exists():
        print("model missing, run `pas fetch-model` first", file=sys.stderr)
        return 1
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    cmd = [
        "docker", "run", "-d", "--name", CONTAINER,
        "-p", f"{args.host_port}:{spec.port}",
        # Same CPU budget the Kubernetes pod will get in Stage 2, so local
        # numbers and cluster numbers are comparable.
        f"--cpus={cfg.hardware.cpus_per_replica}",
        "-v", f"{cfg.model.local_path.parent}:{spec.model_mount}:ro",
        *[f"-e{k}={v}" for k, v in spec.env.items()],
        spec.image, *spec.args,
    ]
    print("$ " + " ".join(cmd))
    t0 = time.perf_counter()
    subprocess.run(cmd, check=True, capture_output=True)
    t_started = time.perf_counter() - t0
    # Poll the health endpoint. This is a crude version of the Stage 3
    # cold-start breakdown: "container started" vs "model ready to serve".
    url = _base_url(args) + spec.health_path
    deadline = time.perf_counter() + args.timeout
    while time.perf_counter() < deadline:
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                print(f"container started in {t_started:.2f}s, ready (health 200) after {time.perf_counter() - t0:.2f}s")
                print(f"serving at {_base_url(args)}  (metrics: {_base_url(args)}{spec.metrics_path})")
                return 0
        except httpx.HTTPError:
            pass   # port not open yet: the process is still starting
        time.sleep(0.1)
    print("server did not become ready; see `docker logs pas-local`", file=sys.stderr)
    return 1


def cmd_stop(cfg: Config, args) -> int:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    print(f"removed {CONTAINER}")
    return 0


async def _smoke(cfg: Config, args) -> int:
    from pas.client import stream_completion

    backend = get_backend(cfg)
    spec = backend.container_spec()
    base = _base_url(args)
    # One TCP connection, reused for all three calls. A Kubernetes Service
    # (kube-proxy) picks a backend pod per *connection*, not per request, so
    # this keeps metrics-before, the request and metrics-after on the same pod.
    # The trace replayer must do the opposite (Stage 4): reused connections
    # would pin traffic to a few pods and skew load balancing.
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=5), limits=limits) as client:
        before = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)
        res = await stream_completion(client, base, backend, args.prompt, args.max_tokens)
        after = parse_prometheus_text((await client.get(base + spec.metrics_path)).text)

    if not res.ok:
        print(f"request FAILED: {res.error}")
        return 1
    # Printed after the request finishes, so terminal output can't affect the timing.
    print(f"--- prompt ---\n{args.prompt}\n")
    print(f"--- response ---\n{res.text.strip()}\n")
    print("--- request (client-side timing) ---")
    print(f"prompt tokens     : {res.prompt_tokens}")
    print(f"completion tokens : {res.completion_tokens} (asked {args.max_tokens}, finish_reason={res.finish_reason})")
    print(f"token chunks seen : {len(res.chunk_times_s)}")
    print(f"TTFT              : {res.ttft_s * 1000:.1f} ms")
    if res.tpot_s is not None:
        print(f"TPOT              : {res.tpot_s * 1000:.1f} ms  (= {1 / res.tpot_s:.1f} tok/s for this one stream)")
    print(f"end-to-end        : {res.e2e_s * 1000:.1f} ms")

    print("\n--- canonical metrics (server-side, after the request) ---")
    canon_before, canon_after = backend.canonical_metrics(before), backend.canonical_metrics(after)
    for m, v in canon_after.items():
        delta = v - canon_before.get(m, 0.0)
        kind = "counter, +%g" % delta if m.endswith("_total") else "gauge"
        print(f"{m:26s}= {v:g}   ({kind})")
    missing = [m.value for m in Metric if m not in backend.metric_map]
    if missing:
        print(f"not exposed by {backend.name}: {', '.join(missing)}")

    # Sanity checks. These turn silent measurement bugs into loud failures.
    problems = []
    if res.completion_tokens != args.max_tokens:
        problems.append("output length not forced (ignore_eos not honored?)")
    gen_delta = canon_after.get("generation_tokens_total", 0) - canon_before.get("generation_tokens_total", 0)
    if gen_delta != res.completion_tokens:
        problems.append(f"server counted {gen_delta:g} generated tokens, client saw {res.completion_tokens}")
    print("\nchecks:", "OK" if not problems else "; ".join(problems))
    return 0 if not problems else 1


def cmd_smoke(cfg: Config, args) -> int:
    return asyncio.run(_smoke(cfg, args))


def cmd_cluster(cfg: Config, args) -> int:
    from pas.deploy import cluster

    if args.action == "render":
        print(cluster.render(cfg))
        return 0
    return {"up": cluster.up, "down": cluster.down, "status": cluster.status}[args.action](cfg)


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", action="append", default=[], help="override YAML file (repeatable)")
    common.add_argument("--set", action="append", default=[], help="override one value: key.path=value (repeatable)")
    common.add_argument("--host-port", type=int, default=18080, help="host port for the local replica")

    p = argparse.ArgumentParser(prog="pas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config", parents=[common]).set_defaults(fn=cmd_config)
    sub.add_parser("fetch-model", parents=[common]).set_defaults(fn=cmd_fetch_model)
    sp = sub.add_parser("serve", parents=[common])
    sp.add_argument("--timeout", type=float, default=120)
    sp.set_defaults(fn=cmd_serve)
    sub.add_parser("stop", parents=[common]).set_defaults(fn=cmd_stop)
    sm = sub.add_parser("smoke", parents=[common])
    sm.add_argument("--prompt", default="Explain in one paragraph why the sky is blue.")
    sm.add_argument("--max-tokens", type=int, default=64)
    sm.set_defaults(fn=cmd_smoke)

    cl = sub.add_parser("cluster", parents=[common])
    cl.add_argument("action", choices=["up", "down", "status", "render"])
    cl.set_defaults(fn=cmd_cluster)

    args = p.parse_args(argv)
    cfg = load_config(args.config, args.set)
    return args.fn(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
