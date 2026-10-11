# Kubernetes manifests and monitoring

This page covers the two modules that turn the config into Kubernetes and monitoring objects. Read `src/pas/deploy/manifests.py` first: it builds the kind cluster config and the model-server objects (Namespace, Deployment, Service, PodMonitor). Then read `src/pas/deploy/monitoring.py`: it builds the Helm values for the Prometheus/Grafana stack and the Grafana dashboard, and it imports names from the first file. Neither module talks to a cluster. They only return Python dicts. `src/pas/deploy/cluster.py` turns those dicts into YAML and hands them to `kind`, `helm` and `kubectl`. To see everything they produce, run `uv run pas cluster render`.

## `src/pas/deploy/manifests.py`

**What this file is for.** It generates, from one `Config`, every Kubernetes object the model server needs, plus the configuration for the local kind cluster. "Generate" means it returns plain Python dicts shaped exactly like Kubernetes YAML. Nothing here runs a command. Because the dicts are built from the config and from the backend's `ContainerSpec`, changing one value in `configs/base.yaml` (CPUs per replica, scrape interval, drain timeout, image tag, emulated startup delay) changes every place it is used, and the saved config of a run fully describes what was deployed.

**Where it fits.** It uses `pas.backends.get_backend` to get the backend (`src/pas/backends/llamacpp.py`), and from it the `ContainerSpec` (image, args, port, health and metrics paths, defined in `src/pas/backends/base.py`) and the drain script (`ModelServerBackend.drain_script` in `src/pas/backends/base.py`). It uses `REPO_ROOT` and `Config` from `src/pas/config.py`, and `POD_NAME_VAR` from `src/pas/backends/base.py`. It is used by `src/pas/deploy/cluster.py` (`kind_config` when creating the cluster and when checking drift, `llm_manifests` for `kubectl apply`, `scrape_pool_prefix` to find our scrape targets, `APP` for `kubectl scale`) and by `src/pas/deploy/monitoring.py` (`APP` and the NodePort numbers). `tests/test_stage2_manifests.py` checks the output: selectors match pod labels, the container matches the backend spec, requests equal limits, the Namespace comes first, ports bind only to localhost, and so on.

### Lines 1–19: module docstring, Kubernetes in one paragraph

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
```

- The docstring is the short course in Kubernetes this file needs. The key idea is **declarative**: you never say "start a container". You submit an *object* that describes the desired state, and *controllers* (loops inside Kubernetes) keep changing the real world until it matches. If a pod dies, the Deployment controller notices "I want 1, I have 0" and makes a new one.
- **Deployment**: "keep N identical pods running from this template". N is the `replicas` field. Every autoscaler (the built-in HPA, KEDA, or the one this project will write) works by editing that one number. That is why `cluster.scale()` is a one-liner.
- **Pod**: the smallest thing Kubernetes runs. Here a pod is one replica: one llama.cpp container plus settings (resources, probes, volumes).
- **Service**: a stable virtual address. Pods come and go and get new IPs; the Service keeps one address and spreads *connections* over the pods that match its label selector *and are ready*. Clients never address a pod directly.
- **PodMonitor**: not a built-in Kubernetes kind. It is a *custom resource* added by the Prometheus operator (installed by the Helm chart in `monitoring.py`). It says "scrape `/metrics` on every pod with this label".
- Last paragraph: the container settings come from the same `ContainerSpec` that `pas serve` uses with plain `docker run`. One source, two consumers, so the laptop docker setup and the cluster setup cannot quietly differ.

### Lines 21–33: imports and constants

```python
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from pas.backends import get_backend
from pas.backends.base import POD_NAME_VAR
from pas.config import REPO_ROOT, Config

APP = "llm-server"   # label shared by Deployment, Service and PodMonitor
# Inside the kind node, the repo's model folder is mounted here (see kind_config).
NODE_MODEL_DIR = "/models"
NODE_PORT_LLM, NODE_PORT_PROM, NODE_PORT_GRAFANA = 30080, 30090, 30300
K8S_DEFAULT_GRACE_S = 30   # Kubernetes' default terminationGracePeriodSeconds
```

- `from __future__ import annotations`: makes type hints lazy strings, so hints like `dict | None` cost nothing at runtime. Standard in this repo.
- `pydantic` provides the small `DrainParams` schema below (`BaseModel` = schema base class, `ConfigDict` = its settings, `Field` = per-field constraints).
- `get_backend(cfg)` returns the backend object named by `cfg.backend.kind` (here llama.cpp). `POD_NAME_VAR` (Stage 4) is the name of the environment variable that tells each replica its own name (`"POD_NAME"`, defined in `backends/base.py`). `REPO_ROOT` is the repo directory, used to build an absolute path to the model folder.
- `APP = "llm-server"`: the name and the label value shared by the Deployment, its pods, the Service and the PodMonitor. In Kubernetes, objects find each other **by labels**, not by direct references. A Service whose selector says `app: llm-server` sends traffic to any pod carrying that label. One constant means one spelling; a typo would make the Service match zero pods, which fails silently (connection refused, no error anywhere). The test file exists largely to catch that.
- `NODE_MODEL_DIR = "/models"`: where the model folder appears *inside the kind node*. (The kind node is itself a Docker container; see `kind_config`.)
- `NODE_PORT_LLM, NODE_PORT_PROM, NODE_PORT_GRAFANA = 30080, 30090, 30300`: fixed **NodePort** numbers (explained at the Service below). Kubernetes only allows NodePorts in the range 30000–32767 by default, hence these values. Tuple unpacking assigns three names in one line.
- `K8S_DEFAULT_GRACE_S = 30`: Kubernetes' default `terminationGracePeriodSeconds`, the time between "please stop" (SIGTERM) and "you are killed" (SIGKILL). Named so the abort path states it reproduces the default on purpose.

### Lines 36–42: `kind_config`, signature and docstring

```python
def kind_config(cfg: Config) -> dict:
    """The kind cluster: a single node, which is also where pods run.

    A multi-node kind cluster on one laptop adds no real resources (all
    "nodes" are containers sharing the same CPUs), only overhead. One node is
    the honest setup here. On the GPU cluster, nodes are real machines.
    """
```

- **kind** ("Kubernetes in Docker") runs a whole Kubernetes node as a Docker container on your laptop. Inside that container run the Kubernetes components and containerd (the container runtime), and your pods run as containers *inside* it. So there are two layers: laptop, then the node container, then the pods.
- The function returns kind's own config format (not a Kubernetes object): `kind create cluster --config <file>` reads it.
- The docstring explains why there is one node: extra kind "nodes" would all be containers sharing the same 20 laptop CPUs, so they would add overhead without adding capacity. On the GPU cluster later, nodes are real machines and this function does not apply.

### Lines 43–52: the node and its model-folder mount

```python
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
```

- `c = cfg.cluster`: a short alias for the `cluster:` section of the config.
- `node: dict = {...}`: one entry of kind's `nodes` list. The annotation `dict` lets the type checker accept the later `node["image"] = ...`.
- `"role": "control-plane"`: this node runs the Kubernetes control plane (API server, scheduler, controllers). With a single-node kind cluster, kind also lets ordinary pods run on it, so it is both brain and worker.
- `extraMounts`: a bind mount from the laptop into the node container, i.e. "make this laptop folder visible inside the node". Three keys:
  - `hostPath`: the laptop folder. `REPO_ROOT / cfg.model.local_dir` is the repo's model folder (`data/models`); `.resolve()` makes it absolute, because kind (via Docker) needs an absolute path; `str(...)` because YAML needs a string, not a `Path`.
  - `containerPath`: where it appears inside the node, `/models`.
  - `readOnly: True`: nothing inside the cluster can modify or corrupt the weights.
- Why mount at all: pods then reuse the GGUF file already on disk instead of downloading it at startup, so cold-start time measures the server starting, not a download. The pod side of this (a `volumeMounts` entry and a `hostPath` volume) is at lines 184 and 187.

### Lines 53–61: port mappings to the laptop

```python
        # A NodePort service listens on a port of the node container. Forward
        # those ports to the laptop, bound to 127.0.0.1 so only this machine
        # can reach them.
        "extraPortMappings": [
            {"containerPort": NODE_PORT_LLM, "hostPort": c.llm_host_port, "listenAddress": "127.0.0.1"},
            {"containerPort": NODE_PORT_PROM, "hostPort": c.prometheus_host_port, "listenAddress": "127.0.0.1"},
            {"containerPort": NODE_PORT_GRAFANA, "hostPort": c.grafana_host_port, "listenAddress": "127.0.0.1"},
        ],
    }
```

- A NodePort Service listens on a port of the *node*. But the node is a Docker container, so that port is not on your laptop yet. `extraPortMappings` asks Docker to forward a laptop port to a node-container port, like `docker run -p`.
- Each entry: `containerPort` is the port inside the node (the NodePort, e.g. 30080), `hostPort` is the port on the laptop (from config, e.g. 8000), and `listenAddress: "127.0.0.1"` binds it only to the loopback interface. Without it Docker binds to `0.0.0.0` (all interfaces), and anyone on your Wi-Fi could reach the model server and the password-free Grafana.
- Three mappings: the model-server Service (8000 → 30080), Prometheus (9090 → 30090) and Grafana (3000 → 30300).
- These are fixed at cluster creation; kind cannot change them later. That is why `cluster.cluster_drift` compares the live node with this function's output and refuses to continue if they differ.

### Lines 62–64: optional node image, and the final object

```python
    if c.node_image:
        node["image"] = c.node_image
    return {"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "name": c.name, "nodes": [node]}
```

- `node_image` is the `kindest/node` image (which Kubernetes version the node runs). `null` in the config means "kind's default", so the key is only added when set. Setting it pins the Kubernetes version, which matters for reproducibility.
- The returned dict is kind's top-level format: `kind: Cluster`, the kind config `apiVersion` (`kind.x-k8s.io/v1alpha4`), the cluster `name` (which also gives the kubectl context `kind-<name>`), and the list with our one node.

### Lines 67–71: `DrainParams`, the schema for drain's settings

```python
class DrainParams(BaseModel):
    """`request_action.params` when policy is drain. Unknown keys (typos) are errors."""

    model_config = ConfigDict(extra="forbid")
    drain_timeout_s: int = Field(ge=1)
```

- `request_action.params` in the config is a free-form dict, because each policy has different settings. This class is the schema for the `drain` policy's settings, the same pattern as each backend's `Params` class.
- `model_config = ConfigDict(extra="forbid")`: an unknown key is an error. Without it, a typo such as `drain_timout_s: 5` would be silently ignored and the drain would quietly use whatever value the code fell back to. That gap was found while writing this walkthrough.
- `drain_timeout_s: int = Field(ge=1)`: required, a whole number of seconds, at least 1. It has no default here: the default value (600) lives only in `configs/base.yaml`.
- `cluster.up()` builds all manifests before creating anything, so a bad value fails at the very start of `pas cluster up`.

### Lines 74–86: `_scale_down_behavior`, what happens to in-flight requests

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
             takes longer than drain_timeout_s, Kubernetes kills the pod anyway.
      replay / migrate  not implemented yet (months 5+).
    """
```

- The leading underscore marks it private to this module. It returns two things that go into the pod template: `terminationGracePeriodSeconds` and an optional `lifecycle` block.
- The docstring names the request actions from the config's `request_action.policy`:
  - **abort**: the Kubernetes default. On scale-down the pod gets SIGTERM at once. NOTES.md (2026-10-05, the "Correction") measured what llama.cpp does: it stops generating but does not exit, so clients see a ~30 s freeze until SIGKILL, then an error. 4 of 6 requests were cut off.
  - **drain**: a preStop hook (below) waits until the server is idle, then Kubernetes sends SIGTERM. Measured: 6/6 requests completed, the removed pods stayed in Terminating about 13 s. While draining, the pod still holds its CPUs (or a GPU later), and those "pinned replica-seconds" are one of the waste categories the Phase 4 study measures.
  - **replay / migrate**: planned for months 5+.

### Lines 87–94: building the grace period and the preStop hook

```python
    action = cfg.request_action.policy
    if action == "abort":
        return K8S_DEFAULT_GRACE_S, None
    if action == "drain":
        timeout = DrainParams.model_validate(cfg.request_action.params).drain_timeout_s
        script = get_backend(cfg).drain_script()
        return timeout, {"preStop": {"exec": {"command": ["sh", "-c", script]}}}
    raise NotImplementedError(f"request_action.policy={action!r} is not implemented yet (only drain, abort)")
```

- `action = cfg.request_action.policy`: `"drain"` in `configs/base.yaml`.
- **abort**: returns the 30 s default and no lifecycle block, so the generated pod looks like a plain Kubernetes pod.
- **drain**:
  - `timeout = DrainParams.model_validate(cfg.request_action.params).drain_timeout_s` checks the params dict against the schema above (typos and non-positive values are rejected) and takes `drain_timeout_s` (600 in the config). It becomes the grace period. The order of events on scale-down is:
    1. The pod is marked for deletion (it gets a `deletionTimestamp`), shows as Terminating, and is removed from the Service's endpoints, so new connections stop going to it (after a short propagation delay in kube-proxy; that is why the drain script sleeps `settle_s` first).
    2. The kubelet runs the **preStop** hook and waits for it to finish.
    3. Then it sends **SIGTERM** to the container's main process.
    4. If the container is still running when `terminationGracePeriodSeconds` have passed *since step 1*, it sends **SIGKILL**, which cannot be caught. The grace clock includes the preStop time, so a drain longer than 600 s is cut off by a kill, which shows up in the pod's events (a hook that fails shows up as a `FailedPreStopHook` warning; NOTES.md checked that none appeared in the end-to-end drain test).
  - `script = get_backend(cfg).drain_script()`: the shell script from `backends/base.py`. It polls the server's own `/metrics` on localhost until running = 0 and queued = 0, treating a missing metric as busy and only "connection refused" as "server gone" (NOTES.md 2026-10-05 review, findings 1 and 2). It is built from the backend's canonical metric names, so a vLLM backend gets a working drain for free.
  - `{"preStop": {"exec": {"command": ["sh", "-c", script]}}}`: an **exec** hook runs a command *inside the container* (as opposed to an `httpGet` hook). `sh -c <script>` passes the whole multi-line script to the shell as one argument.
- Any other policy raises `NotImplementedError` with the offending value. Failing loudly beats quietly deploying a pod that behaves like abort while the run is labelled something else; the test `test_unimplemented_action_fails_loudly` checks this.

### Lines 97–99: `scrape_pool_prefix`

```python
def scrape_pool_prefix(cfg: Config) -> str:
    """How Prometheus names the scrape job our PodMonitor creates: podMonitor/<namespace>/<name>/<index>."""
    return f"podMonitor/{cfg.cluster.namespace}/{APP}/"
```

- When the Prometheus operator turns our PodMonitor into Prometheus config, it names the scrape job `podMonitor/<namespace>/<PodMonitor name>/<endpoint index>`, e.g. `podMonitor/llm/llm-server/0`.
- This returns the prefix up to the index. `cluster.scrape_targets` uses it to pick our model-server targets out of all Prometheus targets, so `pas cluster up` can wait until every ready pod is actually being scraped. It lives here, next to the PodMonitor, so the name is derived from the same `APP` and namespace.

### Line 102: `EMULATED_DELAY_CONTAINER`

```python
EMULATED_DELAY_CONTAINER = "emulated-startup-delay"
```

- The name of the optional init container defined next (Stage 3). It is a module constant so the generated manifest and the code that looks for the container agree on the spelling: `tests/test_stage3.py` imports it to check that a non-zero delay adds exactly this init container. In `kubectl get pods` the pod shows `Init:0/1` while it runs, and `kubectl logs <pod> -c emulated-startup-delay` would address it by this name.

### Lines 105–124: `_init_containers`: the emulated startup delay

```python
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

- `_init_containers(cfg, image, resources)` (Stage 3) returns the list for the pod's `initContainers` field: either empty, or one container that only sleeps. The leading underscore marks it as a helper of `llm_manifests`.
- Why emulate at all: on GPUs a new replica takes ~50 s or more before it can serve (mostly loading weights), and the GPU is reserved, and paid for, the whole time. On this laptop a replica is ready in ~2 s, so an autoscaler that adds replicas "too late" would hardly ever be punished here, and that lateness is one of the effects this project studies (NOTES.md, Plan adjustments, item 3; `cluster.emulated_startup_delay_s` in `configs/base.yaml`).
- The docstring explains why an *init container* is the right tool. An **init container** is a container in a pod that Kubernetes runs to completion *before* any of the normal containers start; if there are several, they run one after another. During that time the pod is already scheduled, so the CPUs it requested are already reserved for it on the node. A sleeping init container therefore reproduces both costs of a slow GPU start: the time until the replica can serve, and the resources held during that time.
- `delay = cfg.cluster.emulated_startup_delay_s` and `if delay <= 0: return []`: with the default 0, the list is empty, so the pod spec is effectively the same as before Stage 3 (an empty `initContainers` list means "none").
- `"name": EMULATED_DELAY_CONTAINER`: the shared name from above.
- `"image": image` with `"imagePullPolicy": "IfNotPresent"`: the docstring's last point. The init container reuses the llama.cpp server image, which `pas cluster up` already loaded into the node, so it adds no download. Any image with a `sh` would do, but another image would first have to be loaded into the node.
- `"command": ["sh", "-c", f"sleep {delay:g}"]`: in Kubernetes, `command` *replaces* the image's entrypoint (here `llama-server`), while `args` only adds to it, as the comment says. `sh -c "sleep 45"` runs the shell's `sleep`. `:g` formats `45.0` as `45` and keeps `0.5` as `0.5`. (Whole seconds are the safe choice: GNU and BusyBox `sleep` accept fractions, but a minimal POSIX `sleep` need not.)
- `"resources": {"requests": resources, "limits": resources}`: the same CPU and memory as the server container. This matters for a Kubernetes rule: a pod's effective request is the *larger* of (the biggest init container's request) and (the sum of the normal containers' requests). With equal values the pod reserves exactly one replica's worth, and requests == limits on every container keeps the pod in the Guaranteed QoS class (see the next chunk).
- Results measured with a non-zero delay are emulated, not laptop truth: the startup profiler puts `emulated_<N>s` into its condition name, and `environment.json` records the value.

### Lines 127–141: `llm_manifests` setup, labels and resources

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

- `spec = get_backend(cfg).container_spec()`: image, args, port, env, health path, metrics path and model mount, the same values `pas serve` gives `docker run`.
- `grace_s, lifecycle = _scale_down_behavior(cfg)`: tuple unpacking of the two values above.
- `ns = cfg.cluster.namespace`: `llm`. A **Namespace** is a named folder for objects; names only need to be unique within one namespace, and queries can be scoped to it (the dashboard filters on `namespace="llm"`).
- `labels`: key/value tags put on the Deployment and its pods. `app` is what selectors match on. `backend` and `model` are informational: they show up in `kubectl get pods --show-labels`, and Prometheus can attach them to metrics if configured to. The same dict object is used twice below, which is why `pas cluster render` prints a YAML anchor (`&id001`) and alias (`*id001`) for it; that is just PyYAML noticing the repeat and has the same meaning as writing it out twice.
- The comment explains **requests == limits**:
  - A **request** is what the scheduler *reserves* on a node for the pod. A pod is only placed on a node with that much unreserved CPU and memory. A **limit** is the most the pod may *use*.
  - When requests equal limits for every resource of every container, Kubernetes gives the pod the **Guaranteed** quality-of-service class: it is the last to be evicted under memory pressure, and its capacity is fixed.
  - Capacity becomes a hard number: at most `floor(node CPUs / cpus_per_replica)` replicas fit. Extra replicas stay **Pending** (unschedulable), which mimics "no free GPU" on a real cluster.
  - The CPU limit is enforced by the Linux **CFS quota**: the kernel lets the container use, for example, 4 CPU-seconds per second of wall time and throttles it beyond that. It limits CPU *time*, not *which* cores. The threads can run on any core, so the laptop's fast P-cores vs slow E-cores remain a noise source (NOTES.md, environment notes).
- `resources`: one dict used for both requests and limits.
  - `f"{cfg.hardware.cpus_per_replica:g}"`: `cpus_per_replica` is a float; the `:g` format drops a useless `.0` (4.0 → `"4"`, 0.5 → `"0.5"`), which Kubernetes accepts as a CPU quantity.
  - `"memory": cfg.hardware.memory_per_replica`: a Kubernetes quantity string like `1Gi` (gibibytes). Going over the memory limit gets the container killed (OOMKilled).

### Lines 142–151: the Deployment, top half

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
```

- Every Kubernetes object has `apiVersion` + `kind` (which type this is; Deployments live in API group `apps`, version `v1`), `metadata` (name, namespace, labels) and usually `spec` (the desired state).
- `"replicas": cfg.cluster.initial_replicas`: how many pods to run right after deployment (1). Autoscalers change this later.
- `"selector": {"matchLabels": {"app": APP}}`: which pods this Deployment owns. It must match the pod template's labels (Kubernetes rejects the Deployment otherwise). It is kept to just `app`. A Deployment's selector cannot be changed after creation, so a minimal selector is also safer: had it included `model`, a later `kubectl apply` with a different model would be rejected.
- `"template"`: the blueprint every pod is stamped from. `template.metadata.labels` are the labels each pod gets; they contain `app: llm-server`, so the selector, the Service and the PodMonitor all match them (checked by `test_selectors_match_pod_labels`).

### Lines 152–172: the pod spec and the container

```python
                    # On scale-down: run the preStop hook (if any), then
                    # SIGTERM. SIGKILL comes once this many seconds have passed
                    # since termination began. See _scale_down_behavior. FLAG
                    # for months 5+: migrate/replay hook in here.
                    "terminationGracePeriodSeconds": grace_s,
                    "initContainers": _init_containers(cfg, spec.image, resources),
                    "containers": [{
                        "name": "server",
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
```

- The comment and `"terminationGracePeriodSeconds": grace_s`: 30 for abort, 600 for drain (see the "Lines 87–94" chunk above for the full preStop → SIGTERM → SIGKILL sequence). The "FLAG for months 5+" marks where migrate/replay hooks would go.
- `"initContainers": _init_containers(cfg, spec.image, resources)` (Stage 3): the emulated-startup sleep from `_init_containers` above, or an empty list when `cluster.emulated_startup_delay_s` is 0. It gets the same image and the same `resources` dict as the server container below.
- `"containers": [...]`: a pod can hold several containers; ours has one.
- `"name": "server"`: the container name. The dashboard's CPU and memory queries filter on `container="server"`.
- `"image": spec.image`: the pinned image tag from config (e.g. `ghcr.io/ggml-org/llama.cpp:server-b11382`). A fixed tag, never `latest`, so every run uses the same server build.
- `"imagePullPolicy": "IfNotPresent"`: use the image already in the node if it is there, and only download otherwise. `cluster.load_image` copies the image into the node beforehand, so a pod start never includes a registry download. That matches the "image pre-pulled" cold-start condition the study wants. (`Always` would contact the registry on every pod start; `Never` would fail if the image were missing.)
- `"args": spec.args`: the llama-server command-line flags (model path, port, threads, slots, context size, `--metrics`). In Kubernetes, `args` are appended to the image's own entrypoint.
- `"env": [...]`: the container's environment variables. Kubernetes wants them as a list of objects, each with a `name` and either a fixed `value` or a `valueFrom` (where to get the value).
- The comment and the first entry (Stage 4) use the *downward API*: Kubernetes' way of passing facts about a pod into the pod itself. `valueFrom.fieldRef.fieldPath: metadata.name` means "set `POD_NAME` to this pod's own name", e.g. `llm-server-6f7c9d8b5-q2xlz`. The name is only known when the pod is created (the Deployment adds a random suffix), so it cannot be written into the manifest directly. Kubernetes then also replaces `$(POD_NAME)` in `args` with that value, which is how llama-server's model alias becomes the pod name and every response says which pod served it (see `llamacpp.py` and `served_by` in `backends/base.py`). That lets a trace replay attribute each request to a replica even though it goes through the Service.
- `*({"name": k, "value": v} for k, v in spec.env.items())` converts the backend spec's own `dict` of variables into `{name, value}` objects and unpacks them (`*`) after the first entry. llama.cpp sets none, so the list holds only `POD_NAME`.
- `"ports": [{"name": "http", "containerPort": spec.port}]`: declares port 8080 and gives it a **name**. Later fields refer to `"http"` instead of the number, so the number lives in one place.
- `"resources": {"requests": resources, "limits": resources}`: requests = limits, so Guaranteed QoS (the comment at lines 132–137).

### Lines 173–187: readiness probe, model volume, optional hook

```python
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
```

- **Readiness probe**: the kubelet calls it repeatedly. A pod whose probe passes is "Ready"; only Ready pods receive Service traffic. llama.cpp's `/health` returns 503 while the model loads and 200 once it can serve, so a starting pod gets no requests until it can answer them.
  - `"httpGet": {"path": spec.health_path, "port": "http"}`: probe by HTTP GET on `/health` at the port named `http`. Any status 200–399 counts as success.
  - `"periodSeconds": 1`: probe every second, the smallest value Kubernetes allows. The moment of "ready" is therefore only known to about 1 s, which is coarse when laptop startups take 2–3 s (NOTES.md; Stage 3 adds server logs as a finer source).
  - `"failureThreshold": 2`: two failures in a row mark the pod not ready. One slow answer does not pull a busy pod out of the Service.
- `"volumeMounts"`: put the volume named `models` at `spec.model_mount` (`/models`) inside the container, read-only. The args point llama-server at `/models/<file>.gguf`.
- `**({"lifecycle": lifecycle} if lifecycle else {})`: dict unpacking. If there is a lifecycle block (drain), add the key `lifecycle`; if not (abort), add nothing. This keeps the abort pod identical to a default Kubernetes pod instead of carrying `lifecycle: null`.
- `"volumes"`: the pod-level definition of the `models` volume. A **hostPath** volume exposes a directory of the *node's* filesystem. Here that is `/models` inside the kind node, which is itself the laptop's `data/models` through `extraMounts`. So the chain is laptop folder → node `/models` → container `/models`. `"type": "Directory"` means "this must already exist as a directory", so a missing mount fails the pod at start, clearly, instead of silently creating an empty folder. (hostPath only works because there is one node; on a real multi-node cluster each node would need the files.)

### Lines 188–203: closing the Deployment; the Service

```python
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
```

- The four closing lines end the pod spec, template, Deployment spec and Deployment dict.
- **Service**: `apiVersion: v1` because Service is a core-group kind. Same name and namespace as the Deployment, which is a convention, not a requirement.
- `"type": "NodePort"`: besides a cluster-internal virtual IP (which every Service gets), Kubernetes opens the same fixed port on every node and forwards it to the Service. kind then forwards laptop `localhost:8000` to that node port (lines 53–61). So a request goes laptop :8000 → node :30080 → Service → one ready pod's :8080.
- `"selector": {"app": APP}`: a Service selector is a plain label map (no `matchLabels` wrapper, unlike a Deployment). It picks the pods to send traffic to.
- `"ports"`: `port` is the port of the Service itself inside the cluster (8080), `targetPort: "http"` is the pod's *named* port, and `nodePort` is the fixed node port 30080. Spreading is per *connection*, and kube-proxy picks a pod at random. NOTES.md saw a 3/3/6 split of 12 requests over 3 pods, which is a load-imbalance effect worth remembering.

### Lines 204–218: the PodMonitor, the Namespace, and apply order

```python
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

- **PodMonitor**: `apiVersion: monitoring.coreos.com/v1` is the Prometheus operator's API group. This kind only exists after the Helm chart has installed its *CustomResourceDefinition* (CRD). That is why `cluster.up` installs monitoring (step 3) before applying these objects (step 5); otherwise `kubectl apply` would answer "no matches for kind PodMonitor".
- `"selector": {"matchLabels": {"app": APP}}`: scrape every pod with this label, in the PodMonitor's own namespace by default. It targets pods directly rather than going through the Service, so each replica gets its own time series, labelled with `pod`, `namespace` and `container` by the operator. The dashboard's `sum by (pod)` relies on that `pod` label.
- `"podMetricsEndpoints"`: one endpoint, index 0 (the `/0` in the job name of `scrape_pool_prefix`): the named port `http`, the path `spec.metrics_path` (`/metrics`, enabled by llama-server's `--metrics` flag), and the scrape `interval` from config, formatted like `5s`. This interval sets how fresh the data in Prometheus can be: anything a controller or the dashboard sees is up to one interval old (NOTES.md, "Prometheus lag").
- `namespace`: the smallest object, just a name.
- `return [namespace, deployment, service, pod_monitor]`: **order matters**. `kubectl apply` handles the objects of one YAML stream in order, and creating the Deployment in namespace `llm` fails if `llm` does not exist yet. So the Namespace goes first (`test_namespace_applies_first`). The PodMonitor goes last; the Deployment and Service do not depend on each other, because a Service can exist before any pod matches it.

### Design notes

- **One config, all YAML.** No YAML files are checked in. Every object is computed from `Config` + backend, and the run's resolved config is saved, so "what exactly was deployed" is recoverable. `pas cluster render` prints the generated YAML for reading.
- **One `ContainerSpec`, two runtimes.** `pas serve` (docker) and the Deployment use the same image, args, port and paths, so laptop measurements and cluster measurements describe the same server. `test_container_matches_backend_spec` enforces it. The one difference (Stage 4) is the replica's name in `$(POD_NAME)`: Kubernetes fills it in from the downward API, `pas serve` replaces it with the container name.
- **Backend-neutral.** Nothing here mentions llama.cpp. The drain script comes from `backend.drain_script()`, built from canonical metric names, so swapping in vLLM means writing a backend module, not editing manifests.
- **Labels are the wiring.** Deployment → pods, Service → pods and PodMonitor → pods are all label matches; a mismatch fails silently. `APP` is the one spelling, and the tests check every selector against the pod labels.
- **Guaranteed QoS as a capacity model.** requests = limits turns "CPUs per replica" into a hard limit on how many replicas fit, standing in for GPUs. The limit is CPU time (CFS quota), not core pinning, so P-core/E-core placement is still noise (NOTES.md). Stage 3 added `hardware.cpuset` only for the local `pas serve` container; on WSL2 even that cannot reliably pick P-cores, because Linux does not see the CPU topology.
- **Emulated startup is explicit and off by default.** The init-container sleep makes the laptop behave like slow-starting GPU replicas for scale-up studies. It is a config value (`cluster.emulated_startup_delay_s`), so it is saved with every result, and runs that use it are labelled as emulated.
- **Drain vs abort is a measured result, not an assumption.** NOTES.md 2026-10-05: abort cut off 4/6 requests after a ~30 s freeze (on SIGTERM llama.cpp stops generating but does not exit or close connections until the SIGKILL); drain completed 6/6, with the removed pods pinned about 13 s each. Every baseline must say which policy it used, because they cost different amounts of replica time.
- **Pitfalls.** Port mappings and mounts are fixed when the kind cluster is created (`cluster_drift` guards this). The PodMonitor CRD must exist before apply. hostPath volumes only work on a single node. The readiness timestamp has about 1 s resolution.

## `src/pas/deploy/monitoring.py`

**What this file is for.** It describes the monitoring stack in two parts. First, the settings ("values") for the kube-prometheus-stack Helm chart, which installs Prometheus, the Prometheus operator, kube-state-metrics and Grafana. Second, the Grafana dashboard "LLM serving (pas)" as a Grafana JSON model, wrapped in a ConfigMap so Grafana loads it automatically. Like `manifests.py`, it only returns dicts.

**Where it fits.** It imports `APP` and the NodePort numbers from `src/pas/deploy/manifests.py`, the backend's `metric_map`, `max_concurrency` and the `Metric` names from `src/pas/backends/base.py` (filled in by `src/pas/backends/llamacpp.py`), and `Config` from `src/pas/config.py`. `src/pas/deploy/cluster.py` uses `helm_values` and `RELEASE`/`NAMESPACE` in step 3 of `up` (`helm upgrade --install`), `dashboard_configmap` in step 4 (`kubectl apply`), and `DASHBOARD_UID` to print the dashboard URL. `tests/test_stage2_manifests.py` checks that the scrape interval reaches kube-state-metrics, that the dashboard is valid JSON scoped to the namespace, and that it uses the backend's metric names.

### Lines 1–14: module docstring, what the chart contains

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
```

- **Prometheus** is a time-series database that *pulls*: every scrape interval it fetches the `/metrics` page of each target and stores every number with a timestamp and labels.
- **The Prometheus operator** lets us declare scrape targets as Kubernetes objects (our PodMonitor) and turns them into Prometheus config.
- **kube-state-metrics** (KSM) watches the Kubernetes API and exports the *state* of objects as metrics: desired replicas, pod phases, readiness, deletion timestamps. The model server does not know how many replicas exist; KSM does. Replica-seconds (cost) accounting will be built on it.
- **Grafana** draws dashboards from Prometheus queries.
- **kubelet/cAdvisor**: the kubelet (the agent on each node) contains cAdvisor, which measures each container's CPU and memory use.
- **Helm**: a package manager for Kubernetes. A *chart* is a set of templated YAML objects; *values* are the settings that fill in the templates. `helm_values` below is that values file.

### Lines 16–30: imports and constants

```python
from __future__ import annotations

import json

from pas.backends import get_backend
from pas.backends.base import Metric
from pas.config import Config
from pas.deploy.manifests import APP, NODE_PORT_GRAFANA, NODE_PORT_PROM
from pas.prom import namespace_selector

RELEASE = "kps"
NAMESPACE = "monitoring"
DATASOURCE = {"type": "prometheus", "uid": "prometheus"}   # uid of the chart's built-in datasource
KUBELET_SCRAPE_S = 10   # cAdvisor (container CPU/memory) scrape interval
DASHBOARD_UID = "pas-llm-serving"   # fixed id -> stable URL: /d/pas-llm-serving
```

- `json` is needed because Grafana stores dashboards as JSON text.
- `Metric` is the enum of canonical metric names; the backend's `metric_map` translates them to server-specific names (`Metric.RUNNING` → `llamacpp:requests_processing`).
- Imports from `manifests`: `APP` (to filter on our Deployment) and two NodePorts, so the port numbers in the kind config and in the Helm values come from one place.
- `namespace_selector` (from `src/pas/prom.py`) returns the PromQL matcher `namespace="llm"`. Every place that filters Prometheus series to the model-server namespace calls it, so the matcher is written once (the repo's one-source-of-truth rule) instead of being typed by hand in five files.
- `RELEASE = "kps"`: the Helm *release* name, our name for this installed copy of the chart. Helm prefixes object names with it.
- `NAMESPACE = "monitoring"`: the monitoring stack lives apart from the model server's `llm` namespace.
- `DATASOURCE`: how a Grafana panel names its data source. The chart creates a Prometheus datasource with uid `prometheus` (as the comment says); referencing it by uid ties every panel to it explicitly.
- `KUBELET_SCRAPE_S = 10`: how often cAdvisor's container CPU/memory numbers are scraped. Slower than the 5 s model-server scrape, which matters for the CPU panel's rate window (line 108).
- `DASHBOARD_UID`: a fixed dashboard id gives a stable URL, `/d/pas-llm-serving`, which `cluster up` prints.

### Lines 33–46: Helm values, disabled components and scrape intervals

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
```

- `fast = f"{cfg.cluster.scrape_interval_s:g}s"`: the configured scrape interval as a Prometheus duration string, e.g. `5s`. (`scrape_interval_s` is an integer ≥ 1, because Prometheus rejects durations like `0.5s`; NOTES.md review finding 4.)
- Each top-level key configures one part of the chart. The comment's reason applies to all the disabled ones: on a laptop VM with limited RAM (7.6 GiB by default, 11 GiB after the `.wslconfig` change in NOTES.md) every component costs RAM, and components that cannot work in kind just produce errors and "target down" noise.
  - `alertmanager`: routes alerts to email/Slack. No alerts here.
  - `nodeExporter`: exports host-level metrics (disk, network, host CPU). Per the comment, it fails on kind's mounts, and per-container numbers from cAdvisor are what we need.
  - `kubeEtcd`, `kubeControllerManager`, `kubeScheduler`: scraping of control-plane internals. Per the comment, not scrapeable in kind as installed, and not needed for this study.
  - `kubeProxy`: scraping of kube-proxy, the component that implements Service routing. Not needed.
- `"kubelet": {"serviceMonitor": {"interval": "10s"}}`: keep kubelet/cAdvisor scraping (the source of `container_cpu_usage_seconds_total` and `container_memory_working_set_bytes`), every 10 s.
- `"kube-state-metrics": {"prometheus": {"monitor": {"interval": fast}}}`: scrape KSM at the same 5 s as the model servers, so replica counts and server load line up in time. `test_scrape_interval_flows_to_podmonitor_and_ksm` checks this.

### Lines 47–59: Prometheus settings

```python
        "prometheus": {
            "service": {"type": "NodePort", "nodePort": NODE_PORT_PROM},
            "prometheusSpec": {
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
```

- `"service": {"type": "NodePort", "nodePort": NODE_PORT_PROM}`: expose Prometheus on node port 30090, which kind forwards to `localhost:9090`. `pas` code (`pas.prom`) and you in a browser reach it there.
- `scrapeInterval: "15s"`: the default for any target that does not set its own interval. Ours do (PodMonitor 5 s, KSM 5 s, kubelet 10 s).
- `evaluationInterval: "15s"`: how often Prometheus evaluates recording and alerting rules. Our dashboard queries are evaluated when Grafana asks, not on this schedule.
- `retention: "3d"`: delete data older than 3 days. The data lives only inside the Prometheus pod (no persistent volume), so deleting the cluster deletes it; experiments export what they need (Stage 5).
- `podMonitorSelectorNilUsesHelmValues: False` (and the same for ServiceMonitors): by default, this chart's Prometheus only picks up monitor objects carrying the Helm release's label. Our PodMonitor does not carry it, so it would be silently ignored and no model-server metrics would ever be recorded. Setting these to `False` means "with no selector given, select all monitors".
- `resources`: Prometheus asks the scheduler for 400 MiB and 0.2 CPU (`200m` = 200 millicores) and may use at most 1500 MiB of memory. No CPU limit is set, so it can burst on idle CPUs. requests ≠ limits makes it "Burstable", which is fine for infrastructure.

### Lines 60–68: Grafana settings

```python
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

- `"service"`: NodePort 30300, forwarded to `localhost:3000`.
- `"adminPassword": "admin"`: a fixed password instead of a random one, acceptable only because of the next line's reasoning (local, loopback-only).
- `"grafana.ini"`: settings written into Grafana's config file. `auth.anonymous` with `enabled: True` and `org_role: "Admin"` means no login page: anyone who reaches the port is an admin. Safe only because the port is bound to 127.0.0.1 (manifests lines 52–59).
- `"sidecar"`: a small helper container next to Grafana that watches for ConfigMaps with a given label (`grafana_dashboard: "1"`) and loads their JSON as dashboards. This is how our dashboard gets in without clicking "import" (see `dashboard_configmap`). `labelValue` is the string `"1"`, because Kubernetes label values are strings.

### Lines 71–87: `_ts`, one Grafana time-series panel

```python
# ---------------------------------------------------------------- dashboard

def _ts(title: str, exprs: list[tuple[str, str]], unit: str, x: int, y: int, w: int = 12, h: int = 8,
        description: str = "", stack: bool = False) -> dict:
    """A Grafana time-series panel. exprs = [(PromQL, legend), ...]."""
    custom = {"lineWidth": 2, "fillOpacity": 10}
    if stack:
        custom["stacking"] = {"mode": "normal"}
    return {
        "type": "timeseries", "title": title, "description": description, "datasource": DATASOURCE,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "fieldConfig": {"defaults": {"unit": unit, "custom": custom}, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["lastNotNull", "max"]},
                    "tooltip": {"mode": "multi"}},
        "targets": [{"refId": chr(65 + i), "expr": e, "legendFormat": leg, "datasource": DATASOURCE}
                    for i, (e, leg) in enumerate(exprs)],
    }
```

- The dashed comment line is a section divider.
- `_ts` builds one **time-series panel** (a line chart). Parameters: `title`; `exprs`, a list of `(PromQL query, legend text)` pairs, one line group per query; `unit`; position `x, y` and size `w, h` on the grid; an optional hover `description`; and `stack`.
- `custom = {"lineWidth": 2, "fillOpacity": 10}`: Grafana's per-panel drawing options: 2-pixel lines, area under each line filled at 10% opacity.
- `if stack: custom["stacking"] = {"mode": "normal"}`: stacked series are drawn on top of each other, so the top edge equals the total. Used for per-pod counts where the sum across pods means something (total running requests).
- The returned dict is Grafana's JSON model of a panel:
  - `type`, `title`, `description`, `datasource`: what kind of panel, its header, hover text, and which data source to query.
  - `gridPos`: Grafana lays dashboards on a grid **24 columns wide**; `x` is the column (0–23), `y` the row in grid units, `w` and `h` the width and height. Default `w=12` is half the width; `h=8` is the usual chart height.
  - `fieldConfig.defaults.unit`: how numbers display. `short` is a plain number with k/M suffixes, `percentunit` shows 0–1 as 0–100%, `bytes` shows KiB/MiB. `overrides: []`: no per-series exceptions.
  - `options.legend`: show the legend as a table on the right, with the last non-null value and the max of each series as columns. `tooltip.mode: "multi"`: hovering shows every series at that time, not just the nearest.
  - `targets`: the queries. `refId` is Grafana's name for each query; `chr(65 + i)` gives `A`, `B`, `C`... (65 is the character code of `A`). `expr` is the PromQL. `legendFormat` names each line; `{{pod}}` is Grafana template syntax meaning "the value of this series' `pod` label".

### Lines 90–92: `_row`, a section header

```python
def _row(title: str, y: int) -> dict:
    """A full-width section header in the dashboard."""
    return {"type": "row", "title": title, "collapsed": False, "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}
```

- A **row** panel is a full-width header (`w: 24`, `h: 1`) that groups the panels below it. `collapsed: False` means it starts open; when a row is not collapsed, its panels are listed at the top level of the dashboard (as here), so `panels: []` stays empty.

### Lines 95–111: `dashboard` setup, metric names and rate windows

```python
def dashboard(cfg: Config) -> dict:
    """The "LLM serving (pas)" dashboard.

    Model-server metric names come from the backend's metric_map (canonical
    name -> server name), so a vLLM backend gets the same dashboard for free.
    """
    backend = get_backend(cfg)
    m = backend.metric_map
    sel = namespace_selector(cfg)
    # rate() window: needs >= 2 scrapes inside it; 6 scrapes smooths noise without hiding bursts.
    win = f"{cfg.cluster.scrape_interval_s * 6}s"
    # cAdvisor is scraped on its own (slower) interval; its rate() window must
    # hold several of *its* samples or the CPU panel goes blank.
    cpu_win = f"{max(cfg.cluster.scrape_interval_s * 6, KUBELET_SCRAPE_S * 4)}s"
    slots = backend.max_concurrency
    gen, prompt = m[Metric.GENERATION_TOKENS_TOTAL], m[Metric.PROMPT_TOKENS_TOTAL]
    running, waiting = m[Metric.RUNNING], m[Metric.WAITING]
```

- The docstring states the key design choice: server metric names are looked up in the backend's `metric_map`, so a vLLM backend gets the same dashboard.
- `m = backend.metric_map`: a short name for the canonical-to-server name table.
- `sel = namespace_selector(cfg)`: a PromQL **label matcher**, `namespace="llm"` (built from `cluster.namespace` in the config), reused in every query so the dashboard only shows our model-server namespace. It comes from the shared helper rather than being built here, so the dashboard, the Stage 2 scripts and the profilers can never disagree on how the namespace filter is spelled.
- `win`: the window for `rate()`. `rate(x[30s])` computes the average per-second increase of a counter over the last 30 s. It needs at least 2 samples inside the window, and a window of exactly 1–2 scrape intervals often holds fewer and draws gaps. 6 scrapes (5 s × 6 = `30s`) smooths noise while keeping bursts visible. The trade-off: a sudden change shows up as a ramp over about 30 s, on top of the up-to-5 s scrape lag.
- `cpu_win`: cAdvisor CPU is scraped every 10 s, not 5 s, so a 30 s window would hold only about 3 cAdvisor samples and the CPU panel went blank at times. `max(5 × 6, 10 × 4)` = `40s` guarantees about 4 cAdvisor samples (NOTES.md review finding 5).
- `slots = backend.max_concurrency`: max requests one replica decodes at once (llama.cpp `-np`, 4).
- The last two lines translate canonical names to llama.cpp names: `gen` = `llamacpp:tokens_predicted_total`, `prompt` = `llamacpp:prompt_tokens_total`, `running` = `llamacpp:requests_processing`, `waiting` = `llamacpp:requests_deferred`.

### Lines 112–121: row 1, demand and throughput

```python
    panels = [
        _row("Demand and throughput", 0),
        _ts("Generated tokens/s (decode)", [
            (f"sum(rate({gen}{{{sel}}}[{win}]))", "total"),
            (f"sum by (pod) (rate({gen}{{{sel}}}[{win}]))", "{{pod}}"),
        ], "short", 0, 1, description="Output tokens produced per second. The work replicas actually do."),
        _ts("Prompt tokens/s (prefill)", [
            (f"sum(rate({prompt}{{{sel}}}[{win}]))", "total"),
            (f"sum by (pod) (rate({prompt}{{{sel}}}[{win}]))", "{{pod}}"),
        ], "short", 12, 1, description="Input tokens processed per second. Spiky: a prompt is processed in one burst."),
```

- `panels = [...]`: the dashboard's panels in order. The `y` positions stack them: row at y=0, charts at y=1 with height 8, next row at y=9, and so on.
- **About the braces.** Inside an f-string, `{x}` inserts a value, `{{` gives a literal `{` and `}}` a literal `}`. So `{gen}{{{sel}}}` is `{gen}` (the metric name), then `{{` → `{`, then `{sel}` → `namespace="llm"`, then `}}` → `}`. The result is `llamacpp:tokens_predicted_total{namespace="llm"}`. The legend `"{{pod}}"` is a plain string, not an f-string, so its double braces reach Grafana unchanged.
- Query A, legend `total`: `sum(rate(llamacpp:tokens_predicted_total{namespace="llm"}[30s]))`, read inside out:
  - `metric{namespace="llm"}`: every series of that counter in our namespace, one per pod.
  - `[30s]`: a range, the last 30 s of samples of each series.
  - `rate(...)`: per-second increase over that range, per series. It handles counter resets (a restarted pod's counter starting again at 0).
  - `sum(...)`: add all series into one number, the cluster-wide tokens/s.
- Query B, legend `{{pod}}`: the same with `sum by (pod)`, which adds up only within each distinct `pod` label value, giving one line per replica.
- `"short", 0, 1`: unit, then x=0 and y=1 (left half). The prompt-tokens panel is identical with the prompt counter at x=12 (right half). Prefill is spiky because a whole prompt is processed in one burst.

### Lines 123–135: row 2, load per replica

```python
        _row("Load per replica", 9),
        _ts("Running requests (in the batch)", [
            (f"sum by (pod) ({running}{{{sel}}})", "{{pod}}"),
        ], "short", 0, 10, w=8, stack=True, description=f"Requests being decoded. Max {slots} per replica."),
        _ts("Queued requests (waiting for a slot)", [
            (f"sum by (pod) ({waiting}{{{sel}}})", "{{pod}}"),
        ], "short", 8, 10, w=8, stack=True,
            description="Queue depth. Any value > 0 means TTFT is growing: requests wait before prefill starts."),
        _ts("Batch occupancy", [
            (f"sum by (pod) ({running}{{{sel}}}) / {slots}", "{{pod}}"),
        ], "percentunit", 16, 10, w=8,
            description=f"Running requests / max concurrency ({slots}). A stand-in for batch pressure when "
                        "the backend exposes no KV-cache usage (llama.cpp)."),
```

- Row header at y=9; three panels of width 8 at x = 0, 8, 16 (8 + 8 + 8 = 24 columns).
- **Running requests**: `sum by (pod) (llamacpp:requests_processing{namespace="llm"})`. This is a **gauge** (a value that goes up and down), so there is no `rate()`. `stack=True`: the stacked top equals the total in-flight requests. The description is an f-string so it inserts `slots` (4).
- **Queued requests**: the same with `requests_deferred`, requests waiting for a free slot. Any value above 0 means time to first token (TTFT) is growing, since those requests have not started prefill.
- **Batch occupancy**: running requests per pod divided by `slots`, i.e. 0–1, shown as % by the `percentunit` unit. `/ 4` divides every series by the number. It stands in for "batch pressure" because llama.cpp exposes no KV-cache usage. The two string pieces of the description are joined by Python's implicit concatenation of adjacent literals.

### Lines 137–150: row 3, the replica count panel (the cost panel)

```python
        _row("Replicas and pod lifecycle", 18),
        _ts("Replicas: desired / holding resources / ready / draining", [
            (f'kube_deployment_spec_replicas{{{sel},deployment="{APP}"}}', "desired"),
            # Counted from pods, not from the Deployment: Deployment status
            # stops counting a pod the moment it starts terminating, but a
            # draining pod still holds its CPUs (or GPU). A pod reserves its
            # resources from being scheduled onto a node until it is deleted;
            # an unschedulable Pending pod (no room) reserves nothing.
            (f'sum(kube_pod_status_scheduled{{{sel},condition="true"}})', "holding resources"),
            (f'kube_deployment_status_replicas_available{{{sel},deployment="{APP}"}}', "ready"),
            (f"count(kube_pod_deletion_timestamp{{{sel}}}) or vector(0)", "draining (terminating)"),
        ], "short", 0, 19, description=(
            "Area under 'holding resources' = replica-seconds = cost. It includes starting pods "
            "(cold start: paid for, not serving) and draining pods (pinned by in-flight requests).")),
```

- Row header at y=18; this panel at x=0, y=19, half width. Four queries on kube-state-metrics:
  - **desired**: `kube_deployment_spec_replicas{namespace="llm",deployment="llm-server"}`: the Deployment's `spec.replicas`, i.e. what the autoscaler asked for. The extra matcher `deployment="llm-server"` picks our Deployment. Matchers inside `{}` are joined by commas and all must hold.
  - **holding resources**: `sum(kube_pod_status_scheduled{namespace="llm",condition="true"})`. KSM exports one series per pod and condition value (`true`/`false`/`unknown`), with value 1 for the one that currently applies. Keeping `condition="true"` and summing counts the pods that have been placed on a node. A scheduled pod has its CPU and memory reserved until it is deleted, whether it is starting, serving or draining. A Pending pod (no room) reserves nothing and is not counted. This is the **cost** line: the area under it is replica-seconds.
  - Why not use the Deployment's own count: the comment explains it, and NOTES.md (review finding 3) confirmed it live. Deployment status stops counting a pod the moment it starts terminating, so during a drain it said 1 while 3 pods held CPUs. Counting from pods fixes that.
  - **ready**: `kube_deployment_status_replicas_available`: pods that are Ready and not terminating, as counted by the Deployment, i.e. replicas actually able to take traffic.
  - **draining (terminating)**: `count(kube_pod_deletion_timestamp{namespace="llm"}) or vector(0)`. KSM only exports `kube_pod_deletion_timestamp` for pods that have a deletion timestamp, i.e. are terminating; its value is that timestamp. `count(...)` counts the series, which is the number of terminating pods. When none exist, `count` returns *nothing* (not 0) and the line would just vanish, so `or vector(0)` falls back to a constant 0.
- The description says what the gap between lines means: the area under "holding resources" includes pods that are paid for but not serving (cold starting, or draining).

### Lines 151–164: pods by phase, and the readiness timeline

```python
        _ts("Pods by phase", [
            (f"sum by (phase) (kube_pod_status_phase{{{sel}}} == 1)", "{{phase}}"),
        ], "short", 12, 19, stack=True, description="Pending = waiting for a node with free CPU; Running = container started."),
        {
            "type": "state-timeline", "title": "Pod readiness timeline", "datasource": DATASOURCE,
            "gridPos": {"x": 0, "y": 27, "w": 24, "h": 7},
            "description": "One lane per pod: when it existed, and when it was ready to serve.",
            "fieldConfig": {"defaults": {"mappings": [{"type": "value", "options": {
                "0": {"text": "not ready", "color": "orange"}, "1": {"text": "ready", "color": "green"}}}]},
                "overrides": []},
            "options": {"showValue": "never", "mergeValues": True},
            "targets": [{"refId": "A", "datasource": DATASOURCE, "legendFormat": "{{pod}}",
                         "expr": f'max by (pod) (kube_pod_status_ready{{{sel},condition="true"}})'}],
        },
```

- **Pods by phase**: `sum by (phase) (kube_pod_status_phase{namespace="llm"} == 1)`. KSM exports, per pod, one series for *each* phase (Pending, Running, Succeeded, Failed, Unknown), with value 1 for the current phase and 0 for the others. `== 1` is a **filter**: it keeps only series whose value is 1 and drops the rest. `sum by (phase)` then counts pods per phase. Stacked, at the right half. Pending = waiting for a node with free CPU; Running = container started (a terminating pod is usually still Running).
- The next dict is written out by hand because it is a different panel type, a **state-timeline**: one horizontal lane per series, coloured by value over time. Placed full width (`w: 24`, `h: 7`) at y=27.
  - `mappings`: a `value` mapping turns raw numbers into labels and colours: 0 → "not ready" (orange), 1 → "ready" (green). Keys are strings because they are JSON object keys.
  - `options`: `showValue: "never"` hides text on the bars; `mergeValues: True` joins consecutive equal values into one long bar instead of many small ones.
  - The query: `max by (pod) (kube_pod_status_ready{namespace="llm",condition="true"})`. `kube_pod_status_ready` with `condition="true"` is 1 while the pod's Ready condition is true, else 0. `max by (pod)` folds any duplicate series for the same pod into one lane per pod. The lanes show when each pod existed and when it could serve; the gap between a lane's start and its turning green is the cold start.

### Lines 166–172: row 4, resources

```python
        _row("Resources", 34),
        _ts("CPU used per pod (cores)", [
            (f'sum by (pod) (rate(container_cpu_usage_seconds_total{{{sel},container="server"}}[{cpu_win}]))', "{{pod}}"),
        ], "short", 0, 35, description=f"Limit = {cfg.hardware.cpus_per_replica:g} cores per pod. Near the limit = CPU-bound."),
        _ts("Memory per pod", [
            (f'sum by (pod) (container_memory_working_set_bytes{{{sel},container="server"}})', "{{pod}}"),
        ], "bytes", 12, 35, description=f"Limit = {cfg.hardware.memory_per_replica}. Exceeding it gets the pod killed (OOMKilled)."),

```

- Row header at y=34; two half-width panels at y=35.
- **CPU used per pod**: `sum by (pod) (rate(container_cpu_usage_seconds_total{namespace="llm",container="server"}[40s]))`.
  - `container_cpu_usage_seconds_total` (from cAdvisor) is a counter of CPU-seconds the container has used since it started. Its `rate()` is CPU-seconds per second, which is "cores in use": 4.0 means four cores busy all the time.
  - `container="server"` selects our container by the name set in the manifest. cAdvisor also reports series for the pod as a whole and for the pod's internal "pause" container, and without this filter `sum by (pod)` would count usage more than once.
  - `[40s]` is `cpu_win` (lines 105–108).
  - The description inserts the per-pod limit (`4` cores via `:g`); a line near the limit means the replica is CPU-bound and the CFS quota is throttling it.
- **Memory per pod**: `container_memory_working_set_bytes`: the container's memory in active use (excluding cache the kernel can easily drop). It is what `kubectl top` reports and what the kubelet uses for eviction decisions, so it is the best single number to compare with the limit. It is a gauge, so no `rate()`. Unit `bytes`. Exceeding the limit (`1Gi`) gets the container OOMKilled.

### Lines 174–187: row 5, a text panel, and the dashboard object

```python
        _row("Latency (TTFT / TPOT / end-to-end)", 43),
        {
            "type": "text", "title": "Where latency comes from", "gridPos": {"x": 0, "y": 44, "w": 24, "h": 4},
            "options": {"mode": "markdown", "content": (
                "Request rate, TTFT, TPOT and end-to-end latency are measured on the client side by the "
                "trace replayer (Stage 4), which will publish its own metrics here. llama.cpp exposes no "
                "request counter or latency histograms; vLLM (Phase 2) also exposes them server-side.")},
        },
    ]
    return {
        "uid": DASHBOARD_UID, "title": "LLM serving (pas)", "schemaVersion": 39, "editable": True,
        "time": {"from": "now-15m", "to": "now"}, "refresh": "5s",
        "panels": panels, "tags": ["pas"],
    }
```

- Row header at y=43, then a **text** panel (no query, no datasource) rendering Markdown at full width. It explains, honestly, why there are no latency charts yet: llama.cpp exposes no request counter or latency histograms, so TTFT/TPOT/end-to-end latency will come from the Stage 4 trace replayer on the client side (vLLM in Phase 2 also exposes them server-side). The three string pieces are joined by implicit concatenation.
- `]` closes the panel list.
- The returned dict is the whole dashboard: `uid` (stable URL), `title`, `schemaVersion: 39` (the version of Grafana's dashboard JSON format; Grafana upgrades older ones on load), `editable` (you can tweak it in the UI, though edits are lost when the sidecar reloads the ConfigMap), `time` (default view: the last 15 minutes up to now), `refresh: "5s"` (re-query every 5 s, matching the scrape interval), `panels`, and `tags` for search.

### Lines 190–196: `dashboard_configmap`

```python
def dashboard_configmap(cfg: Config) -> dict:
    """The dashboard wrapped in a ConfigMap; Grafana's sidecar loads it because of the label."""
    return {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "pas-dashboard", "namespace": NAMESPACE, "labels": {"grafana_dashboard": "1"}},
        "data": {f"{DASHBOARD_UID}.json": json.dumps(dashboard(cfg), indent=1)},
    }
```

- A **ConfigMap** is a Kubernetes object that stores plain key/value text data for other components to read.
- It goes in the `monitoring` namespace, next to Grafana, with the label `grafana_dashboard: "1"`, which is exactly what the Grafana sidecar watches for (lines 59–67). Applying it is enough for the dashboard to appear, with no manual import.
- `data`: one key, `pas-llm-serving.json`, whose value is the dashboard as JSON text. `json.dumps(..., indent=1)` serialises the dict; the indent only makes it readable in `kubectl get configmap -o yaml`.

### Design notes

- **Metric names come from `backend.metric_map`.** Nothing in the dashboard says "llamacpp". A vLLM backend fills its own map and gets the same panels; `test_dashboard_uses_backend_metric_names` guards this. Panels a backend cannot support (KV-cache usage) are replaced by stand-ins (batch occupancy) and say so.
- **Values derived from config, not copied.** The KSM scrape interval, the rate windows and the description texts (slots, CPU and memory limits) are computed from `Config`, and the ports come from `manifests.py`. Changing `scrape_interval_s` updates the PodMonitor, KSM and both windows together.
- **Rate windows.** `rate()` needs at least 2 samples; this code uses about 6 for the 5 s server metrics and at least 4 for the 10 s cAdvisor metrics. A window that is too short draws gaps, one that is too long hides bursts.
- **The cost line counts pods, not the Deployment.** Deployment status hides terminating pods, which under drain still hold CPUs. Counting scheduled pods makes draining (and cold-starting) time visible as cost, which is exactly the waste the project wants to measure (NOTES.md 2026-10-05, finding 3).
- **Prometheus lag.** Everything on this dashboard can be up to one scrape interval old, plus rate-window smoothing. NOTES.md ("Prometheus lag") saw `draining=0` 3 s after a scale-down, and a test counting the previous test's tokens. `scripts/stage2/load_spread.py` now waits 2 scrape intervals (plus 2 s) before its snapshots, and the Stage 6 controller must read pods' `/metrics` directly or allow for the delay.
- **Pitfalls.** Without the `*SelectorNilUsesHelmValues: False` settings our PodMonitor is silently ignored. `count(...)` returns nothing rather than 0 when there are no series, hence `or vector(0)`. In f-strings, PromQL's braces must be doubled. Anonymous admin Grafana is only acceptable because of the localhost-only port binding.
