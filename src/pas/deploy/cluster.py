"""Create, inspect and delete the local kind cluster (`pas cluster up|status|render|down`).

Working with the replicas once the cluster exists (scale, wait, prepare for a
measurement) is in ops.py.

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
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from pas.config import Config
from pas.deploy import monitoring
from pas.deploy.autoscalers import HPA_POLICIES, METRICS_SERVER_VALUES, autoscaler_manifest
from pas.deploy.manifests import DEPLOYMENT_REF, kind_config, llm_manifests, to_yaml
from pas.deploy.ops import (
    apply_model_server,
    cluster_exists,
    kubectl,
    node_container,
    scrape_targets,
    wait_for_scrape_targets,
)
from pas.util import PasError, run

HELM_REPO = ("prometheus-community", "https://prometheus-community.github.io/helm-charts")
KEDA_REPO = ("kedacore", "https://kedacore.github.io/charts")
METRICS_SERVER_REPO = ("metrics-server", "https://kubernetes-sigs.github.io/metrics-server/")


@contextmanager
def _yaml_file(obj: dict) -> Iterator[str]:
    """A temporary YAML file holding `obj`, for tools that only accept a file path (kind, helm)."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(to_yaml(obj))
        f.flush()
        yield f.name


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


# ----------------------------------------------------------------- commands

def render(cfg: Config) -> str:
    """All generated YAML, for reading and learning (`pas cluster render`).

    The autoscaler object appears only for a policy that runs as one, e.g.
    `pas cluster render --set autoscaler.policy=keda`.
    """
    parts = [
        "# ---- kind cluster config ----", to_yaml(kind_config(cfg)),
        "# ---- Helm values for kube-prometheus-stack ----", to_yaml(monitoring.helm_values(cfg)),
        "# ---- model-server objects (kubectl apply) ----", to_yaml(*llm_manifests(cfg)),
    ]
    if cfg.autoscaler.policy in HPA_POLICIES:
        parts += [f"# ---- autoscaler ({cfg.autoscaler.policy}; applied by experiments) ----",
                  to_yaml(autoscaler_manifest(cfg))]
    return "\n".join(parts)


def _helm_install(cfg: Config, release: str, chart: str, version: str, namespace: str,
                  values: dict | None = None, timeout: str = "5m") -> None:
    """`helm upgrade --install`: install the pinned chart version, or bring an existing release in line."""
    with _yaml_file(values or {}) as path:
        run(["helm", "upgrade", "--install", release, chart, "--version", version,
             "--kube-context", cfg.cluster.context, "--namespace", namespace, "--create-namespace",
             "-f", path, "--wait", "--timeout", timeout])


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

    print("[1/7] kind cluster (a Kubernetes node running as a Docker container)")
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

    print("[2/7] load the model-server image into the node (so pods never download it)")
    image = cfg.backend.image
    if image_in_node(cfg, image):
        print(f"  {image} already in node")
    else:
        if run(["docker", "image", "inspect", image], echo=False, capture=True, check=False).returncode != 0:
            run(["docker", "pull", image])
        load_image(cfg, image)

    print("[3/7] monitoring stack (Prometheus, kube-state-metrics, Grafana) via Helm; first install takes a few minutes")
    for repo in (HELM_REPO, KEDA_REPO, METRICS_SERVER_REPO):
        run(["helm", "repo", "add", *repo, "--force-update"], echo=False, capture=True)
    _helm_install(cfg, monitoring.RELEASE, f"{HELM_REPO[0]}/kube-prometheus-stack", c.monitoring_chart_version,
                  monitoring.NAMESPACE, monitoring.helm_values(cfg), timeout="10m")

    print("[4/7] autoscaling components: KEDA (scales on a Prometheus query), metrics-server (CPU for the HPA)")
    _helm_install(cfg, "keda", f"{KEDA_REPO[0]}/keda", c.keda_chart_version, "keda")
    _helm_install(cfg, "metrics-server", f"{METRICS_SERVER_REPO[0]}/metrics-server",
                  c.metrics_server_chart_version, "kube-system", METRICS_SERVER_VALUES)

    print("[5/7] Grafana dashboard")
    run(kubectl(cfg, "apply", "-f", "-"), input=to_yaml(dashboard))

    print("[6/7] model server: Namespace, Deployment, Service, PodMonitor; wait until the replicas are ready")
    apply_model_server(cfg, manifests)

    print("[7/7] wait until Prometheus is actually scraping every model-server pod")
    if not wait_for_scrape_targets(cfg):
        raise PasError("Prometheus is not scraping all model-server pods yet; dashboards would be empty")

    print(f"""
ready.
  model server (via Service) : http://localhost:{c.llm_host_port}      try: uv run pas smoke --target cluster
  Prometheus                 : http://localhost:{c.prometheus_host_port}
  Grafana                    : http://localhost:{c.grafana_host_port}/d/{monitoring.DASHBOARD_UID}   (no login)
  scale by hand              : {" ".join(kubectl(cfg, "-n", c.namespace, "scale", DEPLOYMENT_REF, "--replicas=3"))}""")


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
