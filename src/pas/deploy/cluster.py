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
import sys
import tempfile
import time

import httpx

import yaml

from pas.config import Config
from pas.deploy import monitoring
from pas.deploy.manifests import APP, kind_config, llm_manifests


def _run(cmd: list[str], *, input: str | None = None, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    if not quiet:
        print("  $ " + " ".join(cmd))
    # Flush our own output first, or (when redirected to a file) it appears
    # after the subprocess's output, which writes straight to the file.
    sys.stdout.flush()
    return subprocess.run(cmd, input=input, text=True, check=check,
                          capture_output=quiet)


def _yaml_docs(objs: list[dict]) -> str:
    return yaml.safe_dump_all(objs, sort_keys=False)


def _kubectl(cfg: Config, *args: str) -> list[str]:
    return ["kubectl", "--context", cfg.cluster.context, *args]


def cluster_exists(cfg: Config) -> bool:
    out = _run(["kind", "get", "clusters"], quiet=True, check=False).stdout
    return cfg.cluster.name in out.split()


def _node(cfg: Config) -> str:
    return f"{cfg.cluster.name}-control-plane"


def _image_in_node(cfg: Config, image: str) -> bool:
    """Exact tag match: a substring test would treat ':server-b1138' as present when ':server-b11382' is."""
    out = _run(["docker", "exec", _node(cfg), "crictl", "images", "-o", "json"], quiet=True, check=False).stdout
    try:
        images = json.loads(out)["images"]
    except (ValueError, KeyError):
        return False
    return any(image in (img.get("repoTags") or []) for img in images)


def cluster_drift(cfg: Config) -> list[str]:
    """Settings kind fixes at creation time that differ between the config and the live cluster.

    Port mappings, mounts and the node image can't change on an existing kind
    cluster. Without this check, `cluster up` would silently keep the old
    values and, for example, print a port that isn't mapped.
    """
    info = json.loads(_run(["docker", "inspect", _node(cfg)], quiet=True).stdout)[0]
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


def _load_image(cfg: Config, image: str) -> None:
    """Copy a local Docker image into the kind node's container runtime (containerd).

    Equivalent to `kind load docker-image`, which fails with Docker 29's
    containerd image store: `docker save` lists every architecture in the
    image index (arm64, ...), only amd64 was downloaded, and kind imports
    with --all-platforms, so it fails with "content digest ... not found".
    Exporting only linux/amd64 avoids that.
    """
    print(f"  $ docker save --platform linux/amd64 {image} | docker exec -i {_node(cfg)} ctr -n k8s.io images import -")
    with tempfile.TemporaryFile() as save_err:
        save = subprocess.Popen(["docker", "save", "--platform", "linux/amd64", image],
                                stdout=subprocess.PIPE, stderr=save_err)
        imp = subprocess.run(["docker", "exec", "-i", _node(cfg), "ctr", "--namespace=k8s.io", "images", "import",
                              "--digests", "--snapshotter=overlayfs", "-"],
                             stdin=save.stdout, capture_output=True, text=True)
        save.stdout.close()
        save_rc = save.wait()
        save_err.seek(0)
        if save_rc != 0:
            raise RuntimeError(f"docker save failed: {save_err.read().decode(errors='replace').strip()[-500:]}")
    if imp.returncode != 0:
        raise RuntimeError(f"image import failed: {imp.stderr.strip()[-500:]}")
    if not _image_in_node(cfg, image):
        raise RuntimeError(f"import reported success but {image} is not in the node")


def scrape_targets(cfg: Config) -> dict[str, str]:
    """{pod name: health} for the model-server scrape targets Prometheus knows about."""
    r = httpx.get(f"http://localhost:{cfg.cluster.prometheus_host_port}/api/v1/targets",
                  params={"state": "active"}, timeout=5)
    return {t["labels"].get("pod", "?"): t["health"]
            for t in r.json()["data"]["activeTargets"]
            if t["scrapePool"].startswith(f"podMonitor/{cfg.cluster.namespace}/{APP}/")}


def ready_pods(cfg: Config) -> set[str]:
    out = _run(_kubectl(cfg, "-n", cfg.cluster.namespace, "get", "pods", "-l", f"app={APP}", "-o", "json"),
               quiet=True).stdout
    pods = json.loads(out)["items"]
    # A terminating (draining) pod can still report Ready=True; it's on its way out, so skip it.
    return {p["metadata"]["name"] for p in pods
            if "deletionTimestamp" not in p["metadata"]
            and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))}


def wait_for_scrape_targets(cfg: Config, timeout_s: float = 300) -> bool:
    """Block until every ready model-server pod is a healthy Prometheus target.

    A newly created PodMonitor takes 1-3 minutes to take effect. The operator
    regenerates Prometheus's config into a Secret, the kubelet copies the
    Secret into the Prometheus pod (it syncs periodically, not instantly), and
    a sidecar then tells Prometheus to reload. Traffic sent before that point
    is served but never recorded, so experiments must wait for this too.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            want, have = ready_pods(cfg), scrape_targets(cfg)
            if want and all(have.get(p) == "up" for p in want):
                print(f"  scraping {len(want)} pod(s): " + ", ".join(sorted(want)))
                return True
        except (httpx.HTTPError, KeyError, ValueError, subprocess.CalledProcessError):
            pass   # Prometheus or the API server briefly unreachable / still starting: retry
        time.sleep(3)
    return False


def render(cfg: Config) -> str:
    """All generated YAML, for reading and learning (`pas cluster render`)."""
    parts = [
        "# ---- kind cluster config ----", yaml.safe_dump(kind_config(cfg), sort_keys=False),
        "# ---- Helm values for kube-prometheus-stack ----", yaml.safe_dump(monitoring.helm_values(cfg), sort_keys=False),
        "# ---- model-server objects (kubectl apply) ----", _yaml_docs(llm_manifests(cfg)),
    ]
    return "\n".join(parts)


def up(cfg: Config) -> int:
    for tool in ("docker", "kind", "kubectl", "helm"):
        if not shutil.which(tool):
            print(f"missing tool: {tool}", file=sys.stderr)
            return 1
    if not cfg.model.local_path.exists():
        print("model missing, run `pas fetch-model` first", file=sys.stderr)
        return 1
    c = cfg.cluster

    print("[1/7] kind cluster (a Kubernetes node running as a Docker container)")
    if cluster_exists(cfg):
        print(f"  cluster '{c.name}' already exists, keeping it")
        drift = cluster_drift(cfg)
        if drift:
            print("  the existing cluster doesn't match the config (kind can't change these after creation):",
                  *[f"    - {d}" for d in drift],
                  "  recreate it: uv run pas cluster down && uv run pas cluster up", sep="\n", file=sys.stderr)
            return 1
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
            f.write(yaml.safe_dump(kind_config(cfg)))
            f.flush()
            _run(["kind", "create", "cluster", "--config", f.name, "--wait", "120s"])
    node_image = _run(["docker", "inspect", _node(cfg), "--format", "{{.Config.Image}}"],
                      quiet=True).stdout.strip()
    print(f"  node image: {node_image}")

    print("[2/7] load the model-server image into the node (so pods never download it)")
    image = cfg.backend.image
    if _image_in_node(cfg, image):
        print(f"  {image} already in node")
    else:
        if _run(["docker", "image", "inspect", image], quiet=True, check=False).returncode != 0:
            _run(["docker", "pull", image])
        _load_image(cfg, image)

    print("[3/7] monitoring stack (Prometheus, kube-state-metrics, Grafana) via Helm; first install takes a few minutes")
    _run(["helm", "repo", "add", "prometheus-community", "https://prometheus-community.github.io/helm-charts",
          "--force-update"], quiet=True)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(yaml.safe_dump(monitoring.helm_values(cfg)))
        f.flush()
        _run(["helm", "upgrade", "--install", monitoring.RELEASE, "prometheus-community/kube-prometheus-stack",
              "--version", c.monitoring_chart_version, "--kube-context", c.context,
              "--namespace", monitoring.NAMESPACE, "--create-namespace",
              "-f", f.name, "--wait", "--timeout", "10m"])

    print("[4/7] Grafana dashboard")
    _run(_kubectl(cfg, "apply", "-f", "-"), input=_yaml_docs([monitoring.dashboard_configmap(cfg)]))

    print("[5/7] model server: Namespace, Deployment, Service, PodMonitor")
    _run(_kubectl(cfg, "apply", "-f", "-"), input=_yaml_docs(llm_manifests(cfg)))

    print("[6/7] wait until the replicas are ready")
    _run(_kubectl(cfg, "-n", c.namespace, "rollout", "status", f"deployment/{APP}", "--timeout", "180s"))

    print("[7/7] wait until Prometheus is actually scraping every model-server pod")
    if not wait_for_scrape_targets(cfg):
        print("  Prometheus is not scraping all pods yet; dashboards will be empty for now", file=sys.stderr)
        return 1

    print(f"""
ready.
  model server (via Service) : http://localhost:{c.llm_host_port}      try: uv run pas smoke --host-port {c.llm_host_port}
  Prometheus                 : http://localhost:{c.prometheus_host_port}
  Grafana                    : http://localhost:{c.grafana_host_port}/d/pas-llm-serving   (no login)
  scale by hand              : kubectl --context {c.context} -n {c.namespace} scale deployment/{APP} --replicas=3""")
    return 0


def status(cfg: Config) -> int:
    if not cluster_exists(cfg):
        print(f"no kind cluster named '{cfg.cluster.name}'. Run `pas cluster up`.")
        return 1
    _run(_kubectl(cfg, "get", "nodes", "-o", "wide"))
    _run(_kubectl(cfg, "-n", cfg.cluster.namespace, "get", "deployment,pods,service", "-o", "wide"))
    _run(_kubectl(cfg, "-n", monitoring.NAMESPACE, "get", "pods"))
    try:
        targets = scrape_targets(cfg)
        print("Prometheus scrape targets (model servers): "
              + (", ".join(f"{p}={h}" for p, h in sorted(targets.items())) or "none yet"))
    except httpx.HTTPError as e:
        print(f"Prometheus not reachable: {e}")
    return 0


def down(cfg: Config) -> int:
    if not cluster_exists(cfg):
        print(f"no kind cluster named '{cfg.cluster.name}'")
        return 0
    _run(["kind", "delete", "cluster", "--name", cfg.cluster.name])
    return 0
