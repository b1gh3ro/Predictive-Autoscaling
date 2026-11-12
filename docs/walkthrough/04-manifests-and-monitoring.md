# Kubernetes objects and monitoring

This page covers the three modules that turn the config into Kubernetes and monitoring objects.
Read `manifests.py` first: it builds the kind cluster config and the model-server objects. Then
`monitoring.py`, which imports names from it and builds the Prometheus/Grafana settings, the shared
replica queries and the dashboard. Last, `autoscalers.py` (Stage 5), which builds the KEDA and HPA
objects from both. None of the modules runs a command; they return plain dicts, and
`deploy/cluster.py` hands them to `kind`, `helm` and `kubectl` (`uv run pas cluster render` prints them).

## `src/pas/deploy/manifests.py`

**What it's for.** It builds, from one `Config`, the kind cluster config and the Kubernetes objects
for the model server: Namespace, Deployment, Service and PodMonitor. The container comes from the
backend's `container_spec()`, the same one `pas serve` uses with docker, so laptop and cluster runs
describe the same server. `deploy/cluster.py` and `deploy/ops.py` call it; its scale-down settings
(abort vs drain) come from the Stage 2 measurement in NOTES.md.

### Lines 1–37: module docstring, imports and names

```python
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
```

- The constants are the one spelling of each name. `ops.py` uses `APP_SELECTOR` and
  `DEPLOYMENT_REF` for kubectl; `monitoring.py` uses `APP` and `SERVER_CONTAINER` in queries.
- The three `NODE_PORT_*` values are fixed ports on the kind node; `kind_config` maps them to
  laptop ports from the config.
- `K8S_DEFAULT_GRACE_S` is written down so `abort` reproduces exactly what Kubernetes does by default.

### Lines 40–68: `kind_config`

```python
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
```

- The model folder is mounted into the node once, read-only; pods then mount it from the node
  (`volumes` below). No pod downloads weights, so startup times measure loading, not the network.
- `listenAddress: 127.0.0.1` keeps Grafana (which has no login, see `helm_values`) private to the laptop.
- `node_image` pins the Kubernetes version when set (pin everything, per the engineering rules).

### Lines 71–92: `_scale_down_behavior`: abort or drain

```python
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
```

This is where the [drain / abort](00-index.md#concepts-explained-once-here-pages-link-back) choice
becomes Kubernetes settings.

- **abort** keeps Kubernetes' defaults. Measured in NOTES.md, Stage 2: on a 3 → 1 scale-down,
  4 of 6 requests were lost after a ~30 s freeze.
- **drain** adds a [preStop hook](00-index.md#concepts-explained-once-here-pages-link-back) that
  polls the server's own `/metrics` until nothing is running or queued (`drain_script` in
  `backends/base.py`). Measured: 6/6 requests completed, removed pods stayed Terminating ~13 s.
- The grace period counts from the start of termination, so it covers the hook too:
  `timeout_s` (600 s by default) is the longest a drain can take before a SIGKILL.
- For the scale-down research: a draining pod still
  [holds resources](00-index.md#concepts-explained-once-here-pages-link-back), so drain trades
  lost requests for paid idle time. Replay and migrate will plug in here; the error at the end
  catches a policy added to `plugins.py` but not here.

### Lines 95–102: small helpers

```python
def to_yaml(*objs: dict) -> str:
    """One or more objects as a multi-document YAML string (documents separated by ---)."""
    return yaml.safe_dump_all(objs, sort_keys=False)


def scrape_pool_prefix(cfg: Config) -> str:
    """How Prometheus names the scrape job our PodMonitor creates: podMonitor/<namespace>/<name>/<index>."""
    return f"podMonitor/{cfg.cluster.namespace}/{APP}/"
```

- `sort_keys=False` keeps keys in the order written, so rendered YAML reads like hand-written YAML.
- `scrape_pool_prefix` lets `ops.py` ask Prometheus whether our PodMonitor's targets are up.
  It depends on how the Prometheus operator names jobs, which is why it lives next to the PodMonitor.

### Lines 105–127: `_init_containers`: emulated slow startup

```python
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
```

- On GPUs a replica takes ~50 s+ to load; on this laptop ~2 s. Without the sleep, an autoscaler
  that adds replicas too late would hardly be punished here (NOTES.md, Plan adjustments).
- The sleeping container gets the same `resources` as the server, so the pod holds its CPUs while
  it "loads": a cold start that is paid for but not serving.
- Results with a non-zero delay are emulated, not laptop truth; the profiler puts the delay in
  the condition name.

### Lines 130–144: `llm_manifests`: resources

```python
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
```

- `requests == limits` turns "CPUs per replica" into a hard cap on how many replicas fit on the
  node, standing in for GPUs.
- The cap is on CPU time, not which cores. P-core vs E-core placement stays a noise source.

### Lines 145–160: the Deployment, pod-level settings

```python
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
```

- `replicas` is the number every autoscaler edits; `initial_replicas` is only the start value.
- The selector matches only `app`; the extra `backend` and `model` labels are for reading
  `kubectl get pods --show-labels`, and do not affect which pods the Deployment owns.

### Lines 161–194: the server container

```python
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
```

- `args`, `env`, port and paths all come from `ContainerSpec`; nothing about llama.cpp is written here.
- The `POD_NAME` entry uses the downward API: each pod learns its own name (with the random suffix
  the Deployment adds). The llama.cpp backend puts it in the model alias, so every response says
  which pod served it. That lets a replay attribute requests to replicas through the Service.
- The readiness probe decides when a pod gets traffic. Its 1 s period limits how precisely
  "ready" is known, which is why Stage 3 also reads server logs.
- `lifecycle` (the drain hook) is added only when there is one, so `abort` renders Kubernetes' plain default.

### Lines 195–221: Service, PodMonitor, Namespace

```python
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
```

- The [Service](00-index.md#concepts-explained-once-here-pages-link-back) spreads connections at
  random, not requests evenly: NOTES.md, Stage 2 saw 12 requests split 3/3/6 over 3 pods, and the
  overloaded pod queued. Load tests open a new connection per request for this reason.
- The PodMonitor's `interval` is how old any data in Prometheus can be. Anything that reads it
  (dashboard, a future controller) sees the past by up to one interval (NOTES.md, "Prometheus lag").
- The Namespace comes first in the list so `kubectl apply` creates it before the objects inside it.

## `src/pas/deploy/monitoring.py`

**What it's for.** It configures the monitoring stack (Helm values for kube-prometheus-stack) and
builds the Grafana dashboard. It also owns `replica_queries`, the one definition of the PromQL for
desired, holding, ready and draining replicas, used by the dashboard and by scripts such as
`scripts/stage2/scaledown_inflight.py`; "holding" is the cost measure the Phase 4 study will build
on. `deploy/cluster.py` installs both.

### Lines 1–33: module docstring, imports and names

```python
"""Monitoring: Helm values for kube-prometheus-stack, plus our Grafana dashboard.

kube-prometheus-stack is one Helm chart bundling:
  - Prometheus operator: lets us declare scrape targets as Kubernetes objects (PodMonitor)
  - Prometheus: scrapes /metrics endpoints and stores time series
  - kube-state-metrics: exports Kubernetes *state* as metrics (desired vs
    ready replicas, pod phases, ready timestamps). Needed for the replica-count
    and pod-lifecycle panels, and later for replica-seconds (cost) accounting.
  - Grafana: dashboards
  - kubelet/cAdvisor scraping: per-container CPU and memory usage

Helm is a package manager for Kubernetes: a "chart" is a template of many
YAML objects, and "values" fill in the template's settings.
"""

from __future__ import annotations

import json

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import Config
from pas.deploy.manifests import APP, NODE_PORT_GRAFANA, NODE_PORT_PROM, SERVER_CONTAINER
from pas.prom import namespace_selector

RELEASE = "kps"
NAMESPACE = "monitoring"
# Prometheus's address from inside the cluster (KEDA queries it from there); the
# chart names the Service "<release>-kube-prometheus-stack-prometheus".
PROMETHEUS_IN_CLUSTER = f"http://{RELEASE}-kube-prometheus-stack-prometheus.{NAMESPACE}.svc:9090"
DATASOURCE = {"type": "prometheus", "uid": "prometheus"}   # uid of the chart's built-in datasource
KUBELET_SCRAPE_S = 10   # cAdvisor (container CPU/memory) scrape interval
DASHBOARD_UID = "pas-llm-serving"   # fixed id -> stable URL: /d/pas-llm-serving
```

- `DATASOURCE` points every panel at the chart's built-in Prometheus by its fixed uid.
- `KUBELET_SCRAPE_S` is used twice (Helm values and the CPU panel's window), so it is a constant.
- A fixed `DASHBOARD_UID` gives the dashboard a stable URL across reinstalls.

### Lines 36–73: `helm_values`

```python
def helm_values(cfg: Config) -> dict:
    """Settings for the kube-prometheus-stack chart (what `helm -f values.yaml` receives)."""
    fast = f"{cfg.cluster.scrape_interval_s:g}s"
    return {
        # Components we don't need, or that don't work inside kind. Each one costs RAM and adds noise.
        "alertmanager": {"enabled": False},
        "nodeExporter": {"enabled": False},          # host metrics; fails on kind's mounts and isn't needed
        "kubeEtcd": {"enabled": False},              # control-plane internals: not scrapeable in kind
        "kubeControllerManager": {"enabled": False},
        "kubeScheduler": {"enabled": False},
        "kubeProxy": {"enabled": False},
        "kubelet": {"serviceMonitor": {"interval": f"{KUBELET_SCRAPE_S}s"}},     # container CPU/memory
        # Replica and pod-state metrics at the same resolution as the server metrics.
        "kube-state-metrics": {"prometheus": {"monitor": {"interval": fast}}},
        "prometheus": {
            "service": {"type": "NodePort", "nodePort": NODE_PORT_PROM},
            "prometheusSpec": {
                # Default for targets without their own interval. Ours set one: the model
                # servers' PodMonitor and kube-state-metrics use cluster.scrape_interval_s.
                "scrapeInterval": "15s",
                "evaluationInterval": "15s",
                "retention": "3d",       # stored in the pod only; experiments export what they need (Stage 5)
                # By default the operator only picks up monitors labelled with
                # this Helm release. Accept all of them, including our PodMonitor.
                "podMonitorSelectorNilUsesHelmValues": False,
                "serviceMonitorSelectorNilUsesHelmValues": False,
                "resources": {"requests": {"memory": "400Mi", "cpu": "200m"}, "limits": {"memory": "1500Mi"}},
            },
        },
        "grafana": {
            "service": {"type": "NodePort", "nodePort": NODE_PORT_GRAFANA},
            "adminPassword": "admin",
            # No login for local use. The port is bound to 127.0.0.1, so only this laptop can reach it.
            "grafana.ini": {"auth.anonymous": {"enabled": True, "org_role": "Admin"}},
            # The dashboard sidecar loads any ConfigMap labelled grafana_dashboard=1.
            "sidecar": {"dashboards": {"enabled": True, "label": "grafana_dashboard", "labelValue": "1"}},
        },
    }
```

- Disabled components either don't work in kind or aren't needed; each one costs RAM on a laptop
  VM and adds "target down" noise.
- kube-state-metrics is scraped as often as the model servers, so replica counts and request
  metrics line up in time.
- The two `...NilUsesHelmValues: False` lines are what make Prometheus see our PodMonitor at all.
  Without them, it only watches monitors labelled with this Helm release.
- `retention` keeps data only inside the pod; deleting the cluster deletes it.
- Anonymous Admin login is safe only because the port is bound to 127.0.0.1 (`kind_config`).

### Lines 76–110: `replica_queries`: the shared replica and cost queries

```python
# ---------------------------------------------------------------- shared queries

def requests_in_system_query(cfg: Config) -> str:
    """PromQL: requests running or queued on all model-server replicas together.

    The load signal of the KEDA autoscaler, and how ops.wait_idle tells that the
    replicas are idle. Terminating (draining) pods are still scraped, so their
    in-flight requests count too.
    """
    m = get_backend(cfg).metric_map
    sel = namespace_selector(cfg)
    return f"sum({m[Metric.RUNNING]}{{{sel}}}) + sum({m[Metric.WAITING]}{{{sel}}})"


def replica_queries(cfg: Config) -> dict[str, str]:
    """PromQL for replica counts and cost, from kube-state-metrics. One definition, used by the
    dashboard and by experiment scripts (and later the cost accounting of Phase 4).

    holding  pods that reserve resources: counted from scheduled pods, not from the
             Deployment, because Deployment status stops counting a pod the moment it
             starts terminating while a draining pod still holds its CPUs (or GPU). A pod
             reserves resources from being scheduled until it is deleted; an
             unschedulable Pending pod reserves nothing. Area under it = replica-seconds.
    deployment_counted  what Deployment status reports (excludes terminating pods);
             kept to show the difference.
    """
    sel = namespace_selector(cfg)
    dep = f'{sel},deployment="{APP}"'
    return {
        "desired": f"kube_deployment_spec_replicas{{{dep}}}",
        "holding": f'sum(kube_pod_status_scheduled{{{sel},condition="true"}})',
        "ready": f"kube_deployment_status_replicas_available{{{dep}}}",
        "draining": f"count(kube_pod_deletion_timestamp{{{sel}}}) or vector(0)",
        "deployment_counted": f"kube_deployment_status_replicas{{{dep}}}",
    }
```

- One definition, so the dashboard and experiment scripts can't disagree on what "holding" means.
- `holding` counts scheduled pods rather than reading the Deployment. NOTES.md, Stage 2 review,
  finding 3: during a drain the Deployment said 1 replica while 3 pods held CPUs. Counting pods
  includes pods that are starting (paid, not serving) and draining (paid, finishing old requests),
  which are exactly the waste categories the scale-down research measures.
- `draining` counts pods with a deletion timestamp; `or vector(0)` makes it 0 instead of "no data"
  when none are terminating.
- `deployment_counted` is kept only to show the gap next to `holding`.
- `holding` and `draining` filter by namespace only, not by the `app` label. That is correct while
  the namespace holds only model-server pods.

### Lines 113–132: `_ts`: one time-series panel

```python
# ---------------------------------------------------------------- dashboard

GRID_COLUMNS = 24   # Grafana dashboards are 24 columns wide


def _ts(title: str, exprs: list[tuple[str, str]], unit: str, w: int = 12, h: int = 8,
        description: str = "", stack: bool = False) -> dict:
    """A Grafana time-series panel, w x h grid cells. exprs = [(PromQL, legend), ...]."""
    custom = {"lineWidth": 2, "fillOpacity": 10}
    if stack:
        custom["stacking"] = {"mode": "normal"}
    return {
        "type": "timeseries", "title": title, "description": description, "datasource": DATASOURCE,
        "gridPos": {"w": w, "h": h},
        "fieldConfig": {"defaults": {"unit": unit, "custom": custom}, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["lastNotNull", "max"]},
                    "tooltip": {"mode": "multi"}},
        "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": leg, "datasource": DATASOURCE}
                    for i, (e, leg) in enumerate(exprs)],
    }
```

- Panels get only a size here; `_layout` sets their position.
- `refId` is A, B, C... per query, as Grafana requires.
- The legend table shows last and max values, so a glance gives both "now" and "peak".

### Lines 135–152: `_layout`: automatic panel placement

```python
def _layout(sections: list[tuple[str, list[dict]]]) -> list[dict]:
    """Place panels: each section gets a full-width row header, then its panels left to
    right, wrapping at 24 columns. Adding a panel never needs hand-computed positions."""
    out, y = [], 0
    for title, panels in sections:
        out.append({"type": "row", "title": title, "collapsed": False, "panels": [],
                    "gridPos": {"x": 0, "y": y, "w": GRID_COLUMNS, "h": 1}})
        y += 1
        x, line_h = 0, 0
        for panel in panels:
            w, h = panel["gridPos"]["w"], panel["gridPos"]["h"]
            if x + w > GRID_COLUMNS:          # no room left on this line: start the next one
                x, y, line_h = 0, y + line_h, 0
            panel["gridPos"].update(x=x, y=y)
            out.append(panel)
            x, line_h = x + w, max(line_h, h)
        y += line_h
    return out
```

- Grafana needs an x/y for every panel. Before this helper they were computed by hand, and
  adding a panel meant renumbering everything below it.
- It works like text wrapping: place panels left to right, start a new line when the next one
  doesn't fit, and move down by the tallest panel on the line.
- It writes `x` and `y` into each panel's `gridPos` in place; that is fine because the panels
  are built fresh on every call.

### Lines 155–173: `dashboard`: shared pieces

```python
def dashboard(cfg: Config) -> dict:
    """The "LLM serving (pas)" dashboard.

    Model-server metric names come from the backend's metric_map (canonical
    name -> server name), so a vLLM backend gets the same dashboard for free.
    """
    backend = get_backend(cfg)
    m = backend.metric_map
    sel = namespace_selector(cfg)
    rq = replica_queries(cfg)
    # rate() window: needs >= 2 scrapes inside it; 6 scrapes smooths noise without hiding bursts.
    win = f"{cfg.cluster.scrape_interval_s * 6}s"
    # cAdvisor is scraped on its own (slower) interval; its rate() window must
    # hold several of *its* samples or the CPU panel goes blank.
    cpu_win = f"{max(cfg.cluster.scrape_interval_s * 6, KUBELET_SCRAPE_S * 4)}s"
    slots = backend.max_concurrency
    gen, prompt = m[Metric.GENERATION_TOKENS_TOTAL], m[Metric.PROMPT_TOKENS_TOTAL]
    running, waiting = m[Metric.RUNNING], m[Metric.WAITING]
    container = f'{sel},container="{SERVER_CONTAINER}"'
```

- Metric names come from `backend.metric_map`, so a vLLM backend gets the same dashboard.
- `win` holds 6 scrapes: `rate()` needs at least 2 samples, and more smooth the spikes.
- `cpu_win` exists because cAdvisor is scraped every 10 s; a window sized for the 5 s scrape
  held too few cAdvisor samples and the CPU panel went blank (NOTES.md, Stage 2 review).

### Lines 174–199: throughput and per-replica load panels

```python
    panels = _layout([
        ("Demand and throughput", [
            _ts("Generated tokens/s (decode)", [
                (f"sum(rate({gen}{{{sel}}}[{win}]))", "total"),
                (f"sum by (pod) (rate({gen}{{{sel}}}[{win}]))", "{{pod}}"),
            ], "short", description="Output tokens produced per second. llama.cpp adds a request's tokens "
                                    "when it finishes, so this lags and is spiky (NOTES.md, Stage 4)."),
            _ts("Prompt tokens/s (prefill)", [
                (f"sum(rate({prompt}{{{sel}}}[{win}]))", "total"),
                (f"sum by (pod) (rate({prompt}{{{sel}}}[{win}]))", "{{pod}}"),
            ], "short", description="Input tokens processed per second. Spiky: a prompt is processed in one burst."),
        ]),
        ("Load per replica", [
            _ts("Running requests (in the batch)", [
                (f"sum by (pod) ({running}{{{sel}}})", "{{pod}}"),
            ], "short", w=8, stack=True, description=f"Requests being decoded. Max {slots} per replica."),
            _ts("Queued requests (waiting for a slot)", [
                (f"sum by (pod) ({waiting}{{{sel}}})", "{{pod}}"),
            ], "short", w=8, stack=True,
                description="Queue depth. Any value > 0 means TTFT is growing: requests wait before prefill starts."),
            _ts("Batch occupancy", [
                (f"sum by (pod) ({running}{{{sel}}}) / {slots}", "{{pod}}"),
            ], "percentunit", w=8,
                description=f"Running requests / max concurrency ({slots}). A stand-in for batch pressure when "
                            "the backend exposes no KV-cache usage (llama.cpp)."),
        ]),
```

- Token rates are shown in total and per pod, so uneven load spreading is visible.
- llama.cpp counts a request's output tokens when it finishes, so the decode rate lags and is
  spiky (NOTES.md, Stage 4); it is not a live decode speed.
- Queued > 0 on any pod means TTFT is growing there. Batch occupancy stands in for KV-cache
  usage, which llama.cpp does not export.

### Lines 200–221: replica and pod-lifecycle panels

```python
        ("Replicas and pod lifecycle", [
            _ts("Replicas: desired / holding resources / ready / draining", [
                (rq["desired"], "desired"), (rq["holding"], "holding resources"),
                (rq["ready"], "ready"), (rq["draining"], "draining (terminating)"),
            ], "short", description=(
                "Area under 'holding resources' = replica-seconds = cost. It includes starting pods "
                "(cold start: paid for, not serving) and draining pods (pinned by in-flight requests).")),
            _ts("Pods by phase", [
                (f"sum by (phase) (kube_pod_status_phase{{{sel}}} == 1)", "{{phase}}"),
            ], "short", stack=True, description="Pending = waiting for a node with free CPU; Running = container started."),
            {
                "type": "state-timeline", "title": "Pod readiness timeline", "datasource": DATASOURCE,
                "gridPos": {"w": GRID_COLUMNS, "h": 7},
                "description": "One lane per pod: when it existed, and when it was ready to serve.",
                "fieldConfig": {"defaults": {"mappings": [{"type": "value", "options": {
                    "0": {"text": "not ready", "color": "orange"}, "1": {"text": "ready", "color": "green"}}}]},
                    "overrides": []},
                "options": {"showValue": "never", "mergeValues": True},
                "targets": [{"refId": "A", "datasource": DATASOURCE, "legendFormat": "{{pod}}",
                             "expr": f'max by (pod) (kube_pod_status_ready{{{sel},condition="true"}})'}],
            },
        ]),
```

- The first panel plots all four `replica_queries`. The gap between "holding" and "ready" is the
  cost of cold starts and drains.
- The readiness timeline (one lane per pod) shows when each replica could serve; it is how
  startups and drains are checked by eye.

### Lines 222–245: resource and latency rows, the dashboard object

```python
        ("Resources", [
            _ts("CPU used per pod (cores)", [
                (f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{container}}}[{cpu_win}]))", "{{pod}}"),
            ], "short", description=f"Limit = {cfg.hardware.cpus_per_replica:g} cores per pod. Near the limit = CPU-bound."),
            _ts("Memory per pod", [
                (f"sum by (pod) (container_memory_working_set_bytes{{{container}}})", "{{pod}}"),
            ], "bytes", description=f"Limit = {cfg.hardware.memory_per_replica}. Exceeding it gets the pod killed (OOMKilled)."),
        ]),
        ("Latency (TTFT / TPOT / end-to-end)", [
            {
                "type": "text", "title": "Where latency comes from", "gridPos": {"w": GRID_COLUMNS, "h": 4},
                "options": {"mode": "markdown", "content": (
                    "Request latency (TTFT, TPOT, end-to-end) is measured on the client side, per request, and "
                    "saved in each run's results folder (`requests.jsonl`; compare runs with `pas analyze`). "
                    "llama.cpp exposes no request counter or latency histograms; vLLM (Phase 2) exposes them "
                    "server-side, which would add panels here.")},
            },
        ]),
    ])
    return {
        "uid": DASHBOARD_UID, "title": "LLM serving (pas)", "schemaVersion": 39, "editable": True,
        "time": {"from": "now-15m", "to": "now"}, "refresh": f"{cfg.cluster.scrape_interval_s:g}s",
        "panels": panels, "tags": ["pas"],
    }
```

- The CPU panel shows whether a replica is CPU-bound (near its limit); the memory panel warns of
  an OOM kill.
- The latency row is only text, saying honestly why: llama.cpp exports no latency metrics, so
  latency is measured per request on the client side.
- The dashboard refreshes once per scrape interval; refreshing faster would show nothing new.

### Lines 248–254: `dashboard_configmap`

```python
def dashboard_configmap(cfg: Config) -> dict:
    """The dashboard wrapped in a ConfigMap; Grafana's sidecar loads it because of the label."""
    return {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "pas-dashboard", "namespace": NAMESPACE, "labels": {"grafana_dashboard": "1"}},
        "data": {f"{DASHBOARD_UID}.json": json.dumps(dashboard(cfg), indent=1)},
    }
```

Grafana's sidecar (enabled in `helm_values`) loads any ConfigMap with this label, so installing the
dashboard is one `kubectl apply`, with no clicking in the Grafana UI.

## `src/pas/deploy/autoscalers.py`

**What it's for.** It builds the Kubernetes object for each Stage 5 autoscaler policy: a KEDA
`ScaledObject` for `keda`, a `HorizontalPodAutoscaler` for `hpa_cpu`. `ops.apply_autoscaler` applies
it, `pas cluster render` prints it, and the reaction profiler saves it with each run. Why these two
baselines and these settings: `docs/design/stage5-autoscalers.md`.

### Lines 1–21: module docstring

```python
"""Kubernetes' own autoscalers as policies (Stage 5): the YAML for KEDA and for the plain CPU HPA.

Both end up running the same controller: Kubernetes' Horizontal Pod Autoscaler
(HPA). Every 15 s it reads one metric and sets the Deployment's replica count to

    desired = ceil(current replicas x current value / target)

(for KEDA's per-replica average: ceil(total / target)), unless the ratio is
within 10% of 1 (the tolerance). The two policies differ only in the metric:

  keda     KEDA doesn't scale anything itself. It creates an HPA (named
           keda-hpa-<ScaledObject name>) and serves it our Prometheus query,
           requests running + queued, as an "external metric".
  hpa_cpu  a plain HPA on container CPU, which metrics-server collects from
           the kubelet (not through Prometheus).

`behavior` sets how fast the HPA may move. It is written out in full here
(Kubernetes' default rate limits, windows from the config), so the policy
saved with a result is exactly the one that ran. ops.apply_autoscaler applies
these objects; this module only builds them.
"""
```
The key idea: both policies are the *same* Kubernetes controller, the HPA, with a different metric.
Every 15 s it computes `desired = ceil(current × value / target)` and skips changes within 10% (the
tolerance). KEDA only supplies the metric (our Prometheus query); for the CPU HPA, metrics-server does.
Writing `behavior` out in full means the saved object says exactly how the autoscaler was allowed to
move, instead of relying on defaults that a newer Kubernetes might change.

### Lines 23–38: imports and Kubernetes' defaults

```python
from __future__ import annotations

from pas.config import Config
from pas.deploy.manifests import APP
from pas.deploy.monitoring import PROMETHEUS_IN_CLUSTER, requests_in_system_query
from pas.plugins import params

HPA_POLICIES = ("keda", "hpa_cpu")   # autoscaler policies that run as Kubernetes objects
# Kubernetes' default HPA rate limits: per 15 s, scale up by whichever allows more,
# doubling or +4 pods; scale down by up to 100% (i.e. straight to the recommendation).
K8S_DEFAULT_RATE_PERIOD_S = 15
K8S_DEFAULT_UP_PODS = 4
# The HPA ignores a metric/target ratio within 10% of 1 (cluster-wide controller flag; kept at its default).
K8S_DEFAULT_TOLERANCE = 0.1
# metrics-server needs this in kind: the kubelet's serving certificate is self-signed.
METRICS_SERVER_VALUES = {"args": ["--kubelet-insecure-tls"]}
```
- `HPA_POLICIES` is the one list of policies that run as Kubernetes objects; `cluster.render` and the
  reaction profiler check against it.
- The rate limits and the tolerance are Kubernetes' own defaults, named here rather than in
  `configs/base.yaml` (like `K8S_DEFAULT_GRACE_S` in `manifests.py`): we record them, we don't tune them.
  The tolerance is a cluster-wide controller flag, so it can't be set per HPA here anyway.
- `METRICS_SERVER_VALUES` is the Helm values for metrics-server, used by `cluster.up`.

### Lines 41–65: the HPA's name and `behavior`

```python
def hpa_name(cfg: Config) -> str:
    """Name of the HPA object the configured policy runs on (KEDA creates and names its own)."""
    return f"keda-hpa-{APP}" if cfg.autoscaler.policy == "keda" else APP


def _behavior(p) -> dict:
    """HPA `behavior`: stabilization windows from the config, Kubernetes' default rate limits.

    Stabilization window: the HPA acts on the highest (scale-down) or lowest
    (scale-up) recommendation of the last N seconds. A 300 s scale-down window
    means a replica stays at least 5 minutes after the load that needed it is gone.
    """
    period = K8S_DEFAULT_RATE_PERIOD_S
    return {
        "scaleUp": {
            "stabilizationWindowSeconds": p.scale_up_window_s,
            "selectPolicy": "Max",
            "policies": [{"type": "Percent", "value": 100, "periodSeconds": period},
                         {"type": "Pods", "value": K8S_DEFAULT_UP_PODS, "periodSeconds": period}],
        },
        "scaleDown": {
            "stabilizationWindowSeconds": p.scale_down_window_s,
            "policies": [{"type": "Percent", "value": 100, "periodSeconds": period}],
        },
    }
```
- KEDA creates the HPA itself and names it `keda-hpa-<ScaledObject name>`. Code that reads the HPA's
  status (`ops.hpa_status`, the reaction profiler) needs that name.
- A **stabilization window** smooths decisions over time. With a 300 s scale-down window, the HPA uses
  the *highest* recommendation of the last 5 minutes, so a replica stays at least 5 minutes after the
  load that needed it has gone. That is a deliberate cost (it avoids flapping), and one the Phase 4
  study wants to measure. The scale-up window is 0: scale up at once.
- The rate policies limit each step: every 15 s, up by whichever is more, +100% (doubling) or +4 pods
  (`selectPolicy: Max`), and down by up to 100%. On the laptop (max 4 replicas) the +4 rule allows
  1 → 4 in one step; doubling would allow only 1 → 2.

### Lines 68–96: the KEDA ScaledObject

```python
def autoscaler_manifest(cfg: Config) -> dict:
    """The ScaledObject (keda) or HorizontalPodAutoscaler (hpa_cpu) for the configured policy."""
    policy = cfg.autoscaler.policy
    if policy not in HPA_POLICIES:
        raise ValueError(f"autoscaler.policy={policy!r} is not a Kubernetes autoscaler")
    p = params(cfg, "autoscaler")
    c = cfg.cluster
    metadata = {"name": APP, "namespace": c.namespace, "labels": {"app": APP}}
    if policy == "keda":
        return {
            "apiVersion": "keda.sh/v1alpha1",
            "kind": "ScaledObject",
            "metadata": metadata,
            "spec": {
                "scaleTargetRef": {"name": APP},   # the Deployment
                "minReplicaCount": c.min_replicas,
                "maxReplicaCount": c.max_replicas,
                "advanced": {"horizontalPodAutoscalerConfig": {"behavior": _behavior(p)}},
                "triggers": [{
                    "type": "prometheus",
                    # AverageValue: the HPA divides the query's total by the number of
                    # ready pods and compares that with the threshold.
                    "metricType": "AverageValue",
                    "metadata": {
                        "serverAddress": PROMETHEUS_IN_CLUSTER,
                        "query": requests_in_system_query(cfg),   # must return one value: it is a sum
                        "threshold": f"{p.target_per_replica:g}",   # KEDA wants strings here
                    },
                }],
```
- `scaleTargetRef` names the Deployment; min and max come from `cluster.min_replicas`/`max_replicas`.
- The trigger asks Prometheus, from inside the cluster (`PROMETHEUS_IN_CLUSTER`), for
  `requests_in_system_query`: running plus queued requests over all replicas. The query must return
  a single number, which is why it is a sum.
- `metricType: AverageValue` with `threshold: 3` means "3 requests per replica": the HPA divides the
  total by the number of ready pods and compares. 8 requests in the system → ceil(8 / 3) = 3 replicas.
- KEDA's own `pollingInterval` and `cooldownPeriod` only matter for scaling to and from zero, which
  we never do (`min_replicas` is 1). They are left out.

### Lines 97–112: the CPU HPA

```python
            },
        }
    return {
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": metadata,
        "spec": {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": APP},
            "minReplicas": c.min_replicas,
            "maxReplicas": c.max_replicas,
            "behavior": _behavior(p),
            # Utilization = CPU used / CPU requested (4 cores per pod), averaged over pods.
            "metrics": [{"type": "Resource", "resource": {
                "name": "cpu", "target": {"type": "Utilization", "averageUtilization": p.target_utilization_pct}}}],
        },
    }
```
- `autoscaling/v2` is the current HPA API, which has `behavior`.
- `Utilization` is CPU used divided by CPU *requested* (4 cores per pod), averaged over pods. A target
  of 70% means "add replicas while pods use more than 2.8 cores on average". On llama.cpp CPU is a poor
  signal: one request already uses ~62% and a full replica ~96% (NOTES.md, Stage 5), so this policy
  can't tell "busy" from "overloaded". That is why it is the naive baseline.

