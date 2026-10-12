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


def dashboard_configmap(cfg: Config) -> dict:
    """The dashboard wrapped in a ConfigMap; Grafana's sidecar loads it because of the label."""
    return {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "pas-dashboard", "namespace": NAMESPACE, "labels": {"grafana_dashboard": "1"}},
        "data": {f"{DASHBOARD_UID}.json": json.dumps(dashboard(cfg), indent=1)},
    }
