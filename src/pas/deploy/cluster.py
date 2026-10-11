"""Create, inspect and delete the local kind cluster.

`pas cluster up` is idempotent: running it again changes nothing that is
already right. Kubernetes encourages this style. `kubectl apply` and
`helm upgrade --install` both mean "make it look like this", not "create".

Every kubectl/helm call passes the context explicitly (kind-<name>), so pas
can never modify another cluster your kubeconfig knows about, such as the
GPU cluster later.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import yaml

from pas.config import Config, load_config
from pas.deploy import monitoring
from pas.deploy.manifests import APP, kind_config, llm_manifests, scrape_pool_prefix
from pas.prom import Prometheus, namespace_selector
from pas.util import PasError, run, wait_until

HELM_REPO = ("prometheus-community", "https://prometheus-community.github.io/helm-charts")


# ------------------------------------------------------------------ helpers

def to_yaml(*objs: dict) -> str:
    """One or more objects as a multi-document YAML string (documents separated by ---)."""
    return yaml.safe_dump_all(objs, sort_keys=False)


@contextmanager
def _yaml_file(obj: dict) -> Iterator[str]:
    """A temporary YAML file holding `obj`, for tools that only accept a file path (kind, helm)."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(to_yaml(obj))
        f.flush()
        yield f.name


def kubectl(cfg: Config, *args: str) -> list[str]:
    """A kubectl command pinned to this cluster's context."""
    return ["kubectl", "--context", cfg.cluster.context, *args]


def node_container(cfg: Config) -> str:
    """Name of the Docker container that *is* the kind node."""
    return f"{cfg.cluster.name}-control-plane"


def cluster_exists(cfg: Config) -> bool:
    out = run(["kind", "get", "clusters"], echo=False, capture=True, check=False).stdout
    return cfg.cluster.name in out.split()


def scale(cfg: Config, replicas: int) -> None:
    """Set the Deployment's replica count. This one number is what every autoscaler changes."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "scale", f"deployment/{APP}", f"--replicas={replicas}"),
        echo=False, capture=True)


def restore_base_config() -> None:
    """Put the cluster back as configs/base.yaml describes it, including the replica count.

    `kubectl apply` leaves the replica count alone when it hasn't changed in
    the manifest (it was changed with `kubectl scale`), so it is set explicitly.
    Measurement scripts call this in `finally`, so a crash never leaves e.g.
    4 replicas holding 16 CPUs.
    """
    base = load_config()
    apply_model_server(base)
    scale(base, base.cluster.initial_replicas)


def wait_rollout(cfg: Config, timeout_s: int = 180) -> None:
    """Block until the Deployment's desired replicas all exist and are ready."""
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "rollout", "status", f"deployment/{APP}",
                "--timeout", f"{timeout_s}s"))


# ------------------------------------------------------------ cluster state

def apply_model_server(cfg: Config, manifests: list[dict] | None = None) -> None:
    """Make the model-server objects match `cfg` (kubectl apply), then wait for the rollout.

    Measurements call this first, so the replicas they measure were deployed
    from exactly the config saved with their results.
    """
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(*(manifests or llm_manifests(cfg))))
    wait_rollout(cfg)


def cluster_drift(cfg: Config) -> list[str]:
    """Settings kind fixes at creation time that differ between the config and the live cluster.

    Port mappings, mounts and the node image can't change on an existing kind
    cluster. Without this check, `cluster up` would silently keep the old
    values and, for example, print a port that isn't mapped.
    """
    info = json.loads(run(["docker", "inspect", node_container(cfg)], echo=False, capture=True).stdout)[0]
    want = kind_config(cfg)["nodes"][0]
    problems = []
    bound = {(b["HostIp"], int(b["HostPort"]), int(cport.split("/")[0]))
             for cport, binds in (info["HostConfig"]["PortBindings"] or {}).items() for b in binds or []}
    for m in want["extraPortMappings"]:
        if (m["listenAddress"], m["hostPort"], m["containerPort"]) not in bound:
            problems.append(f"port {m['listenAddress']}:{m['hostPort']} -> {m['containerPort']} is not mapped")
    mounts = {(mt["Source"], mt["Destination"]) for mt in info["Mounts"]}
    for m in want["extraMounts"]:
        if (m["hostPath"], m["containerPath"]) not in mounts:
            problems.append(f"mount {m['hostPath']} -> {m['containerPath']} is missing")
    if cfg.cluster.node_image and info["Config"]["Image"] != cfg.cluster.node_image:
        problems.append(f"node image is {info['Config']['Image']}, config wants {cfg.cluster.node_image}")
    return problems


def image_in_node(cfg: Config, image: str) -> bool:
    """Exact tag match: a substring test would treat ':server-b1138' as present when ':server-b11382' is."""
    out = run(["docker", "exec", node_container(cfg), "crictl", "images", "-o", "json"],
              echo=False, capture=True, check=False).stdout
    try:
        images = json.loads(out)["images"]
    except (ValueError, KeyError):
        return False
    return any(image in (img.get("repoTags") or []) for img in images)


def load_image(cfg: Config, image: str) -> None:
    """Copy a local Docker image into the kind node's container runtime (containerd).

    Equivalent to `kind load docker-image`, which fails with Docker 29's
    containerd image store: `docker save` lists every architecture in the
    image index (arm64, ...), only amd64 was downloaded, and kind imports
    with --all-platforms, so it fails with "content digest ... not found".
    Exporting only linux/amd64 avoids that.
    """
    node = node_container(cfg)
    print(f"  $ docker save --platform linux/amd64 {image} | docker exec -i {node} ctr -n k8s.io images import -")
    # Two processes connected by a pipe: docker save writes the image as a
    # tar stream to stdout, and ctr inside the node reads it from stdin.
    with tempfile.TemporaryFile() as save_err:
        save = subprocess.Popen(["docker", "save", "--platform", "linux/amd64", image],
                                stdout=subprocess.PIPE, stderr=save_err)
        imp = subprocess.run(["docker", "exec", "-i", node, "ctr", "--namespace=k8s.io", "images", "import",
                              "--digests", "--snapshotter=overlayfs", "-"],
                             stdin=save.stdout, capture_output=True, text=True)
        save.stdout.close()
        save_rc = save.wait()
        save_err.seek(0)
        if save_rc != 0:
            raise PasError(f"docker save failed: {save_err.read().decode(errors='replace').strip()[-500:]}")
    if imp.returncode != 0:
        raise PasError(f"image import failed: {imp.stderr.strip()[-500:]}")
    if not image_in_node(cfg, image):
        raise PasError(f"import reported success but {image} is not in the node")


def pods(cfg: Config) -> list[dict]:
    """All model-server pods, as Kubernetes JSON objects (including ones starting or terminating)."""
    out = run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", f"app={APP}", "-o", "json"),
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


def wait_settled(cfg: Config, replicas: int, timeout_s: float = 300) -> None:
    """Scale to `replicas` and wait until exactly that many pods exist, all ready, none terminating."""
    scale(cfg, replicas)

    def settled() -> bool:
        current = pods(cfg)
        return len(current) == replicas and all(is_ready(p) for p in current)

    if not wait_until(settled, timeout_s, interval_s=0.5, retry_on=(subprocess.CalledProcessError,)):
        raise PasError(f"deployment did not settle at {replicas} ready replicas within {timeout_s:g}s")


def wait_idle(cfg: Config, timeout_s: float = 900) -> bool:
    """Wait until no model-server replica is running or queueing any request (via Prometheus).

    Leftover work from a previous run (e.g. requests whose client already timed
    out, if the server keeps processing them) would otherwise slow down the next
    measurement. Idle must be seen on two checks a full scrape interval apart,
    because Prometheus data is up to one scrape interval old.
    """
    from pas.backends import get_backend
    from pas.backends.base import Metric

    m = get_backend(cfg).metric_map
    sel = namespace_selector(cfg)
    busy = f"sum({m[Metric.RUNNING]}{{{sel}}}) + sum({m[Metric.WAITING]}{{{sel}}})"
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


def drop_page_cache(cfg: Config) -> None:
    """Make Linux forget cached file contents (including the model file), so the next read hits the disk.

    The kind node is a privileged container sharing the kernel with WSL, so
    this clears the cache of the whole WSL VM. It's harmless, just slower afterwards.
    """
    run(["docker", "exec", node_container(cfg), "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"],
        echo=False, capture=True)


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


# ----------------------------------------------------------------- commands

def render(cfg: Config) -> str:
    """All generated YAML, for reading and learning (`pas cluster render`)."""
    return "\n".join([
        "# ---- kind cluster config ----", to_yaml(kind_config(cfg)),
        "# ---- Helm values for kube-prometheus-stack ----", to_yaml(monitoring.helm_values(cfg)),
        "# ---- model-server objects (kubectl apply) ----", to_yaml(*llm_manifests(cfg)),
    ])


def up(cfg: Config) -> None:
    """Create or update everything. Raises PasError on an expected problem."""
    missing = [t for t in ("docker", "kind", "kubectl", "helm") if not shutil.which(t)]
    if missing:
        raise PasError(f"missing tools: {', '.join(missing)}")
    cfg.model.require_local_path()
    c = cfg.cluster
    # Generate every object up front: a config error (e.g. a typo in
    # request_action.params) then fails here, before anything is created.
    manifests = llm_manifests(cfg)
    dashboard = monitoring.dashboard_configmap(cfg)

    print("[1/6] kind cluster (a Kubernetes node running as a Docker container)")
    if cluster_exists(cfg):
        print(f"  cluster '{c.name}' already exists, keeping it")
        drift = cluster_drift(cfg)
        if drift:
            raise PasError("the existing cluster doesn't match the config (kind can't change these after creation):\n"
                           + "\n".join(f"  - {d}" for d in drift)
                           + "\nrecreate it: uv run pas cluster down && uv run pas cluster up")
    else:
        with _yaml_file(kind_config(cfg)) as path:
            run(["kind", "create", "cluster", "--config", path, "--wait", "120s"])
    node_image = run(["docker", "inspect", node_container(cfg), "--format", "{{.Config.Image}}"],
                     echo=False, capture=True).stdout.strip()
    print(f"  node image: {node_image}")

    print("[2/6] load the model-server image into the node (so pods never download it)")
    image = cfg.backend.image
    if image_in_node(cfg, image):
        print(f"  {image} already in node")
    else:
        if run(["docker", "image", "inspect", image], echo=False, capture=True, check=False).returncode != 0:
            run(["docker", "pull", image])
        load_image(cfg, image)

    print("[3/6] monitoring stack (Prometheus, kube-state-metrics, Grafana) via Helm; first install takes a few minutes")
    run(["helm", "repo", "add", *HELM_REPO, "--force-update"], echo=False, capture=True)
    with _yaml_file(monitoring.helm_values(cfg)) as values:
        run(["helm", "upgrade", "--install", monitoring.RELEASE, f"{HELM_REPO[0]}/kube-prometheus-stack",
             "--version", c.monitoring_chart_version, "--kube-context", c.context,
             "--namespace", monitoring.NAMESPACE, "--create-namespace",
             "-f", values, "--wait", "--timeout", "10m"])

    print("[4/6] Grafana dashboard")
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(dashboard))

    print("[5/6] model server: Namespace, Deployment, Service, PodMonitor; wait until the replicas are ready")
    apply_model_server(cfg, manifests)


    print("[6/6] wait until Prometheus is actually scraping every model-server pod")
    if not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping all model-server pods yet; dashboards would be empty")

    print(f"""
ready.
  model server (via Service) : http://localhost:{c.llm_host_port}      try: uv run pas smoke --target cluster
  Prometheus                 : http://localhost:{c.prometheus_host_port}
  Grafana                    : http://localhost:{c.grafana_host_port}/d/{monitoring.DASHBOARD_UID}   (no login)
  scale by hand              : {" ".join(kubectl(cfg, "-n", c.namespace, "scale", f"deployment/{APP}", "--replicas=3"))}""")


def status(cfg: Config) -> None:
    if not cluster_exists(cfg):
        raise PasError(f"no kind cluster named '{cfg.cluster.name}'. Run: uv run pas cluster up")
    run(kubectl(cfg, "get", "nodes", "-o", "wide"))
    run(kubectl(cfg, "-n", cfg.cluster.namespace, "get", "deployment,pods,service", "-o", "wide"))
    run(kubectl(cfg, "-n", monitoring.NAMESPACE, "get", "pods"))
    try:
        targets = scrape_targets(cfg)
        print("Prometheus scrape targets (model servers): "
              + (", ".join(f"{p}={h}" for p, h in sorted(targets.items())) or "none yet"))
    except httpx.HTTPError as e:
        print(f"Prometheus not reachable: {e}")


def down(cfg: Config) -> None:
    if not cluster_exists(cfg):
        print(f"no kind cluster named '{cfg.cluster.name}'")
        return
    run(["kind", "delete", "cluster", "--name", cfg.cluster.name])
