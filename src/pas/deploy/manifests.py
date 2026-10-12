"""Generate Kubernetes YAML from the config.

Kubernetes is *declarative*. You don't tell it "start a container". You give
it objects that describe the state you want ("I want 3 copies of this
container"), and its controllers keep working until reality matches. The
objects used here:

  Deployment  "keep N identical pods running from this template". Changing
              `replicas` is how every autoscaler acts, whether that's HPA,
              KEDA or our own controller: each one just edits this number.
  Pod         one running replica: our llama.cpp container plus its settings.
  Service     a stable virtual address that spreads connections over all
              *ready* pods matching a label. Clients never see individual pods.
  PodMonitor  (a Prometheus-operator object) "scrape /metrics on every pod
              with this label".

The model-server container comes from the same ContainerSpec that
`pas serve` uses with docker, so the laptop and cluster setups cannot drift.
"""

from __future__ import annotations

import yaml

from pas.backends import get_backend
from pas.backends.base import POD_NAME_VAR
from pas.config import REPO_ROOT, Config
from pas.plugins import params

APP = "llm-server"                    # name and `app` label of the Deployment, Service, PodMonitor and pods
APP_SELECTOR = f"app={APP}"           # kubectl label selector for the model-server pods
DEPLOYMENT_REF = f"deployment/{APP}"  # how kubectl names the Deployment
SERVER_CONTAINER = "server"           # the model-server container inside each pod
# Inside the kind node, the repo's model folder is mounted here (see kind_config).
NODE_MODEL_DIR = "/models"
NODE_PORT_LLM, NODE_PORT_PROM, NODE_PORT_GRAFANA = 30080, 30090, 30300
K8S_DEFAULT_GRACE_S = 30   # Kubernetes' default terminationGracePeriodSeconds


def kind_config(cfg: Config) -> dict:
    """The kind cluster: a single node, which is also where pods run.

    A multi-node kind cluster on one laptop adds no real resources (all
    "nodes" are containers sharing the same CPUs), only overhead. One node is
    the honest setup here. On the GPU cluster, nodes are real machines.
    """
    c = cfg.cluster
    node: dict = {
        "role": "control-plane",
        # Make the model files visible inside the node container, so pods can
        # mount them without downloading. Read-only: nothing can corrupt the weights.
        "extraMounts": [{
            "hostPath": str((REPO_ROOT / cfg.model.local_dir).resolve()),
            "containerPath": NODE_MODEL_DIR,
            "readOnly": True,
        }],
        # A NodePort service listens on a port of the node container. Forward
        # those ports to the laptop, bound to 127.0.0.1 so only this machine
        # can reach them.
        "extraPortMappings": [
            {"containerPort": NODE_PORT_LLM, "hostPort": c.llm_host_port, "listenAddress": "127.0.0.1"},
            {"containerPort": NODE_PORT_PROM, "hostPort": c.prometheus_host_port, "listenAddress": "127.0.0.1"},
            {"containerPort": NODE_PORT_GRAFANA, "hostPort": c.grafana_host_port, "listenAddress": "127.0.0.1"},
        ],
    }
    if c.node_image:
        node["image"] = c.node_image
    return {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "name": c.name, "nodes": [node]}


def _scale_down_behavior(cfg: Config) -> tuple[int, dict | None]:
    """(terminationGracePeriodSeconds, lifecycle) for the configured request action.

    What happens to in-flight requests when a pod is removed:
      abort  Kubernetes' default: SIGTERM right away. llama.cpp stops
             generating and hangs until SIGKILL 30 s later, so every running
             request is lost (after a 30 s freeze, as measured).
      drain  a preStop hook waits until the server is idle, then SIGTERM.
             The pod keeps holding its CPUs/GPU while draining: these are the
             "pinned replica-seconds" the Phase 4 study measures. If draining
             takes longer than timeout_s, Kubernetes kills the pod anyway.
      replay / migrate  not implemented yet (months 5+).
    """
    action = cfg.request_action.policy
    if action == "abort":
        return K8S_DEFAULT_GRACE_S, None
    if action == "drain":
        p = params(cfg, "request_action")   # DrainParams, validated
        script = get_backend(cfg).drain_script(p.settle_s, p.poll_s)
        return p.timeout_s, {"preStop": {"exec": {"command": ["sh", "-c", script]}}}
    # pas.plugins rejects unknown policies at config load; this catches one registered there but not here.
    raise NotImplementedError(f"request_action.policy={action!r} has no Kubernetes behaviour yet")


def to_yaml(*objs: dict) -> str:
    """One or more objects as a multi-document YAML string (documents separated by ---)."""
    return yaml.safe_dump_all(objs, sort_keys=False)


def scrape_pool_prefix(cfg: Config) -> str:
    """How Prometheus names the scrape job our PodMonitor creates: podMonitor/<namespace>/<name>/<index>."""
    return f"podMonitor/{cfg.cluster.namespace}/{APP}/"


EMULATED_DELAY_CONTAINER = "emulated-startup-delay"


def _init_containers(cfg: Config, image: str, resources: dict) -> list[dict]:
    """Optional init container that emulates a slow (GPU-like) startup. Empty when the delay is 0.

    Kubernetes runs init containers to completion, in order, before starting
    the main container, and the pod already holds its reserved resources
    meanwhile. A container that just sleeps N seconds is therefore a faithful
    stand-in for "a replica that costs money but can't serve yet", which is
    what a GPU replica is while loading ~50 s+ of weights. It reuses the
    server image (already on the node) with `sh -c sleep`.
    """
    delay = cfg.cluster.emulated_startup_delay_s
    if delay <= 0:
        return []
    return [{
        "name": EMULATED_DELAY_CONTAINER,
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["sh", "-c", f"sleep {delay:g}"],   # override the image's entrypoint (llama-server)
        "resources": {"requests": resources, "limits": resources},
    }]


def llm_manifests(cfg: Config) -> list[dict]:
    spec = get_backend(cfg).container_spec()
    grace_s, lifecycle = _scale_down_behavior(cfg)
    ns = cfg.cluster.namespace
    labels = {"app": APP, "backend": cfg.backend.kind, "model": cfg.model.name}
    # requests == limits gives the pod "Guaranteed" quality of service. The
    # scheduler reserves exactly this much CPU, so at most
    # floor(node CPUs / cpus_per_replica) replicas fit: a hard capacity limit,
    # like GPUs on a real node. The limit is enforced by the Linux CFS quota
    # (CPU *time*). It does NOT pin the pod to specific cores, so P-core vs
    # E-core noise remains (see NOTES.md).
    resources = {
        "cpu": f"{cfg.hardware.cpus_per_replica:g}",   # 4.0 -> "4", 0.5 -> "0.5"
        "memory": cfg.hardware.memory_per_replica,
    }
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": APP, "namespace": ns, "labels": labels},
        "spec": {
            "replicas": cfg.cluster.initial_replicas,
            "selector": {"matchLabels": {"app": APP}},
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    # On scale-down: run the preStop hook (if any), then
                    # SIGTERM. SIGKILL comes once this many seconds have passed
                    # since termination began. See _scale_down_behavior. FLAG
                    # for months 5+: migrate/replay hook in here.
                    "terminationGracePeriodSeconds": grace_s,
                    "initContainers": _init_containers(cfg, spec.image, resources),
                    "containers": [{
                        "name": SERVER_CONTAINER,
                        "image": spec.image,
                        # The image is pre-loaded into the node (cluster.load_image),
                        # so startup never includes a registry download. That
                        # matches the "image pre-pulled" cold-start condition.
                        "imagePullPolicy": "IfNotPresent",
                        "args": spec.args,
                        "env": [
                            # The downward API: Kubernetes fills in the pod's own name.
                            {"name": POD_NAME_VAR, "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
                            *({"name": k, "value": v} for k, v in spec.env.items()),
                        ],
                        "ports": [{"name": "http", "containerPort": spec.port}],
                        "resources": {"requests": resources, "limits": resources},
                        # Readiness gates traffic: the Service only sends
                        # requests to pods whose probe passes. /health returns
                        # 200 only after the model is loaded. periodSeconds=1 is
                        # the Kubernetes minimum, so "ready" is only known to
                        # within ~1 s, which matters for measuring 2 s laptop
                        # startups (Stage 3 also uses server logs).
                        "readinessProbe": {
                            "httpGet": {"path": spec.health_path, "port": "http"},
                            "periodSeconds": 1,
                            "failureThreshold": 2,
                        },
                        "volumeMounts": [{"name": "models", "mountPath": spec.model_mount, "readOnly": True}],
                        **({"lifecycle": lifecycle} if lifecycle else {}),
                    }],
                    "volumes": [{"name": "models", "hostPath": {"path": NODE_MODEL_DIR, "type": "Directory"}}],
                },
            },
        },
    }
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": APP, "namespace": ns, "labels": {"app": APP}},
        "spec": {
            # NodePort = also reachable on a fixed port of the node, which kind
            # forwards to localhost:<llm_host_port>.
            "type": "NodePort",
            "selector": {"app": APP},
            "ports": [{"name": "http", "port": spec.port, "targetPort": "http", "nodePort": NODE_PORT_LLM}],
        },
    }
    pod_monitor = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PodMonitor",
        "metadata": {"name": APP, "namespace": ns, "labels": {"app": APP}},
        "spec": {
            "selector": {"matchLabels": {"app": APP}},
            "podMetricsEndpoints": [{
                "port": "http",
                "path": spec.metrics_path,
                "interval": f"{cfg.cluster.scrape_interval_s:g}s",
            }],
        },
    }
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}}
    return [namespace, deployment, service, pod_monitor]
