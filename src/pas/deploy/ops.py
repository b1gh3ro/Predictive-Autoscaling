"""Runtime operations on the model-server replicas: what experiments call.

`cluster.py` builds and tears down the cluster; this module works with the
replicas once the cluster exists. The usual entry point for an experiment is
`prepare_replicas`, inside a `measurement_session`:

    with measurement_session():                    # restores the cluster afterwards, even on a crash
        prepare_replicas(cfg, 3)                   # deploy cfg, exactly 3 ready replicas, scraped, idle
        ...measure...

Every kubectl call passes the context explicitly (kind-<name>), so pas can
never modify another cluster your kubeconfig knows about.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from pas.backends import get_backend
from pas.config import Config, load_config
from pas.deploy.autoscalers import autoscaler_manifest, hpa_name
from pas.deploy.manifests import APP_SELECTOR, DEPLOYMENT_REF, llm_manifests, scrape_pool_prefix, to_yaml
from pas.deploy.monitoring import requests_in_system_query
from pas.prom import Prometheus
from pas.util import PasError, run, wait_until

IDLE_TIMEOUT_S = 900   # leftover requests can take minutes each on the laptop (300 s client timeout)
KEDA_CRD = "scaledobjects.keda.sh"


def kubectl(cfg: Config, *args: str) -> list[str]:
    """A kubectl command pinned to this cluster's context."""
    return ["kubectl", "--context", cfg.cluster.context, *args]


def node_container(cfg: Config) -> str:
    """Name of the Docker container that *is* the kind node."""
    return f"{cfg.cluster.name}-control-plane"


def cluster_exists(cfg: Config) -> bool:
    out = run(["kind", "get", "clusters"], echo=False, capture=True, check=False).stdout
    return cfg.cluster.name in out.split()


# ---------------------------------------------------------------- replicas

def scale(cfg: Config, replicas: int) -> None:
    """Set the Deployment's replica count. This one number is what every autoscaler changes."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "scale", DEPLOYMENT_REF, f"--replicas={replicas}"),
        echo=False, capture=True)


def wait_rollout(cfg: Config, timeout_s: int = 180) -> None:
    """Block until the Deployment's desired replicas all exist and are ready."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "rollout", "status", DEPLOYMENT_REF, "--timeout", f"{timeout_s}s"))


def apply_model_server(cfg: Config, manifests: list[dict] | None = None) -> None:
    """Make the model-server objects match `cfg` (kubectl apply), then wait for the rollout.

    Measurements call this first (via prepare_replicas), so the replicas they
    measure were deployed from exactly the config saved with their results.
    """
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(*(manifests or llm_manifests(cfg))))
    wait_rollout(cfg)


def pods(cfg: Config) -> list[dict]:
    """All model-server pods, as Kubernetes JSON objects (including ones starting or terminating)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", APP_SELECTOR, "-o", "json"),
              echo=False, capture=True).stdout
    return json.loads(out)["items"]


def is_ready(pod: dict) -> bool:
    """Ready condition is True and the pod is not shutting down.

    A terminating (draining) pod can still report Ready=True; it's on its way out, so it doesn't count.
    """
    return ("deletionTimestamp" not in pod["metadata"]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", [])))


def ready_pods(cfg: Config) -> set[str]:
    """Names of model-server pods that are Ready and not shutting down."""
    return {p["metadata"]["name"] for p in pods(cfg) if is_ready(p)}


def scale_and_settle(cfg: Config, replicas: int, timeout_s: float = 300) -> None:
    """Scale to `replicas` and wait until exactly that many pods exist, all ready, none terminating."""
    scale(cfg, replicas)

    def settled() -> bool:
        current = pods(cfg)
        return len(current) == replicas and all(is_ready(p) for p in current)

    if not wait_until(settled, timeout_s, interval_s=0.5, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"deployment did not settle at {replicas} ready replicas within {timeout_s:g}s")


# ---------------------------------------------------------------- monitoring state

def scrape_targets(cfg: Config) -> dict[str, str]:
    """{pod: health} of the model-server targets Prometheus is scraping."""
    return Prometheus(cfg).targets(scrape_pool_prefix(cfg))


def wait_for_scrape_targets(cfg: Config, timeout_s: float = 300) -> bool:
    """Block until every ready model-server pod is a healthy Prometheus target.

    A newly created PodMonitor takes 1-3 minutes to take effect. The operator
    regenerates Prometheus's config into a Secret, the kubelet copies the
    Secret into the Prometheus pod (it syncs periodically, not instantly), and
    a sidecar then tells Prometheus to reload. Traffic sent before that point
    is served but never recorded, so experiments must wait for this too.
    """
    def all_scraped() -> bool:
        want, have = ready_pods(cfg), scrape_targets(cfg)
        return bool(want) and all(have.get(p) == "up" for p in want)

    # Prometheus or the API server can be briefly unreachable while starting: retry.
    ok = wait_until(all_scraped, timeout_s, interval_s=3,
                    retry_on=(httpx.HTTPError, KeyError, ValueError, subprocess.CalledProcessError))
    if ok:
        print("  scraping: " + ", ".join(sorted(ready_pods(cfg))))
    return ok


def wait_idle(cfg: Config, timeout_s: float = IDLE_TIMEOUT_S) -> bool:
    """Wait until no model-server replica is running or queueing any request (via Prometheus).

    Leftover work from a previous run (e.g. requests whose client already timed
    out, if the server keeps processing them) would otherwise slow down the next
    measurement. Idle must be seen on two checks a full scrape interval apart,
    because Prometheus data is up to one scrape interval old.
    """
    busy = requests_in_system_query(cfg)
    prom = Prometheus(cfg)
    idle_since: list[float] = []

    def idle_long_enough() -> bool:
        # No data (None) means unknown, never idle: e.g. nothing is being scraped.
        if prom.query_scalar(busy) != 0:
            idle_since.clear()
            return False
        idle_since.append(time.monotonic())
        return idle_since[-1] - idle_since[0] >= cfg.cluster.scrape_interval_s

    return wait_until(idle_long_enough, timeout_s, interval_s=1, retry_on=(httpx.HTTPError,))


# ---------------------------------------------------------------- autoscalers

def apply_autoscaler(cfg: Config) -> dict:
    """Create (or update) the ScaledObject or HPA of the configured policy; returns what was applied."""
    manifest = autoscaler_manifest(cfg)
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(manifest), echo=False, capture=True)
    return manifest


def remove_autoscalers(cfg: Config) -> None:
    """Delete every ScaledObject and HPA in the model-server namespace, and wait until they are gone.

    Only one thing may set the replica count: a leftover HPA (e.g. from a
    crashed run) would fight the next experiment. Deleting also clears the
    HPA's memory of past recommendations (its stabilization window). The
    ScaledObject goes first, since KEDA would otherwise recreate its HPA. A
    cluster without KEDA installed has no ScaledObject type: nothing to delete.
    """
    ns = ["-n", cfg.cluster.namespace]
    if run(kubectl(cfg, "get", "crd", KEDA_CRD), echo=False, capture=True, check=False).returncode == 0:
        run(kubectl(cfg, *ns, "delete", "scaledobjects", "--all", "--ignore-not-found"), echo=False, capture=True)
    run(kubectl(cfg, *ns, "delete", "hpa", "--all", "--ignore-not-found"), echo=False, capture=True)


def hpa_status(cfg: Config) -> dict:
    """The status of the configured policy's HPA object (raises CalledProcessError if it doesn't exist yet)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "hpa", hpa_name(cfg), "-o", "json"),
              echo=False, capture=True).stdout
    return json.loads(out).get("status", {})


def wait_autoscaler_active(cfg: Config, timeout_s: float = 180) -> None:
    """Block until the HPA reports ScalingActive=True: it exists and can read its metric.

    For hpa_cpu this needs metrics-server to have CPU samples of the pods
    (it collects every 15 s); for keda, KEDA must have created its HPA and
    answered a first metric query.
    """
    def active() -> bool:
        conditions = hpa_status(cfg).get("conditions", [])
        return any(c["type"] == "ScalingActive" and c["status"] == "True" for c in conditions)

    if not wait_until(active, timeout_s, interval_s=1, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"autoscaler {hpa_name(cfg)} not active within {timeout_s:g}s; "
                       f"see: {' '.join(kubectl(cfg, '-n', cfg.cluster.namespace, 'describe', 'hpa'))}")


# ---------------------------------------------------------------- experiment helpers

def prepare_replicas(cfg: Config, replicas: int, *, scraped: bool = True, idle: bool = True) -> None:
    """Get the cluster ready to measure: deploy `cfg`, exactly `replicas` ready pods, then optionally
    wait until Prometheus scrapes them all and until they are idle. Raises PasError otherwise."""
    if not cluster_exists(cfg):
        raise PasError("no cluster; run: uv run pas cluster up")
    apply_model_server(cfg)
    scale_and_settle(cfg, replicas)
    if scraped and not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping every replica; the measurement would go unrecorded")
    if idle and not wait_idle(cfg):
        raise PasError(f"replicas are still busy with earlier requests after {IDLE_TIMEOUT_S / 60:g} minutes")


def require_healthy(cfg: Config, url: str, hint: str) -> None:
    """A PasError with `hint` unless the model server at `url` answers its health check."""
    try:
        httpx.get(url + get_backend(cfg).container_spec().health_path, timeout=5).raise_for_status()
    except httpx.HTTPError as e:
        raise PasError(f"no healthy model server at {url} ({e}); {hint}") from e


def drop_page_cache(cfg: Config) -> None:
    """Make Linux forget cached file contents (including the model file), so the next read hits the disk.

    The kind node is a privileged container sharing the kernel with WSL, so
    this clears the cache of the whole WSL VM. On WSL it is not a real cold
    read anyway: Windows caches the virtual disk (NOTES.md, Stage 3).
    """
    run(["docker", "exec", node_container(cfg), "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"],
        echo=False, capture=True)


def restore_base_config() -> None:
    """Put the cluster back as configs/base.yaml describes it, including the replica count.

    Autoscalers are removed first, or one would keep changing the replica
    count. `kubectl apply` leaves the replica count alone when it hasn't
    changed in the manifest (it was changed with `kubectl scale`), so it is
    set explicitly.
    """
    base = load_config()
    remove_autoscalers(base)
    apply_model_server(base)
    scale(base, base.cluster.initial_replicas)


@contextmanager
def measurement_session() -> Iterator[None]:
    """Wrap a measurement script: line-buffered output, and the cluster restored afterwards.

    Line buffering: printed lines appear in a log file immediately, instead of
    in multi-kilobyte blocks (the log otherwise looks stuck for minutes).
    Restoring in `finally` means a crash never leaves e.g. 4 replicas holding 16 CPUs.
    If the restore itself fails while the measurement already failed (e.g. the
    cluster is gone), it is reported as a warning so the original error stays
    the one you see. It restores configs/base.yaml as is: a script that
    overrides cluster.name or cluster.namespace must clean up that cluster itself.
    """
    sys.stdout.reconfigure(line_buffering=True)
    failed = False
    try:
        yield
    except BaseException:
        failed = True
        raise
    finally:
        try:
            restore_base_config()
            print("cluster restored to the base config")
        except Exception as e:
            if not failed:
                raise
            print(f"WARNING: could not restore the cluster to the base config: {e}", file=sys.stderr)
