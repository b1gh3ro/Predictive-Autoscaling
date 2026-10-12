"""Generated Kubernetes objects (pas.deploy.manifests, pas.deploy.monitoring) and cluster drift.

A common silent Kubernetes failure is a label mismatch: a Service whose
selector matches no pods gives "connection refused" with no error anywhere,
and a PodMonitor that matches no pods simply records no data.
"""

import json
import subprocess

from pas.backends import get_backend
from pas.config import load_config
from pas.deploy.manifests import EMULATED_DELAY_CONTAINER, kind_config, llm_manifests
from pas.deploy.monitoring import dashboard, dashboard_configmap, helm_values, replica_queries


def _objs(cfg):
    return {o["kind"]: o for o in llm_manifests(cfg)}


def _pod(cfg):
    return _objs(cfg)["Deployment"]["spec"]["template"]["spec"]


def test_selectors_match_pod_labels(cfg):
    o = _objs(cfg)
    pod_labels = o["Deployment"]["spec"]["template"]["metadata"]["labels"]
    for sel in (o["Deployment"]["spec"]["selector"]["matchLabels"],
                o["Service"]["spec"]["selector"],
                o["PodMonitor"]["spec"]["selector"]["matchLabels"]):
        assert sel.items() <= pod_labels.items()


def test_container_matches_backend_spec(cfg):
    spec = get_backend(cfg).container_spec()
    c = _pod(cfg)["containers"][0]
    assert c["image"] == spec.image and c["args"] == spec.args
    assert c["readinessProbe"]["httpGet"]["path"] == spec.health_path


def test_guaranteed_qos_and_config_driven_resources():
    cfg = load_config(sets=["hardware.cpus_per_replica=2", "cluster.initial_replicas=3"])
    dep = _objs(cfg)["Deployment"]
    res = dep["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res["requests"] == res["limits"] == {"cpu": "2", "memory": "1Gi"}
    assert dep["spec"]["replicas"] == 3


def test_scrape_interval_flows_to_podmonitor_and_ksm():
    cfg = load_config(sets=["cluster.scrape_interval_s=2"])
    assert _objs(cfg)["PodMonitor"]["spec"]["podMetricsEndpoints"][0]["interval"] == "2s"
    assert helm_values(cfg)["kube-state-metrics"]["prometheus"]["monitor"]["interval"] == "2s"


def test_namespace_is_applied_first(cfg):
    assert llm_manifests(cfg)[0]["kind"] == "Namespace"   # kubectl apply goes in order


def test_kind_mounts_models_and_binds_localhost_only(cfg):
    node = kind_config(cfg)["nodes"][0]
    assert node["extraMounts"][0]["hostPath"].endswith("data/models")
    assert all(m["listenAddress"] == "127.0.0.1" for m in node["extraPortMappings"])


def test_pod_name_reaches_the_container(cfg):
    env = _pod(cfg)["containers"][0]["env"]
    assert {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}} in env


# ---------------------------------------------------------------- scale-down behaviour

def test_drain_adds_prestop_hook_and_grace_period():
    pod = _pod(load_config(sets=["request_action.params.drain.timeout_s=123"]))
    assert pod["terminationGracePeriodSeconds"] == 123
    script = pod["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1]
    # Waits on the backend's running AND queued metrics.
    assert "llamacpp:requests_processing" in script and "llamacpp:requests_deferred" in script


def test_abort_has_no_hook():
    assert "lifecycle" not in _pod(load_config(sets=["request_action.policy=abort"]))["containers"][0]


def test_emulated_delay_adds_an_init_container_only_when_set(cfg):
    assert _pod(cfg)["initContainers"] == []
    init = _pod(load_config(sets=["cluster.emulated_startup_delay_s=45"]))["initContainers"]
    assert len(init) == 1 and init[0]["name"] == EMULATED_DELAY_CONTAINER
    assert init[0]["command"] == ["sh", "-c", "sleep 45"]
    # Same resources as the server: it emulates a replica that costs while loading.
    assert init[0]["resources"] == _pod(cfg)["containers"][0]["resources"]


# ---------------------------------------------------------------- dashboard

def _exprs(cfg):
    return [t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", [])]


def test_dashboard_is_valid_json_and_scoped_to_the_namespace():
    cfg = load_config(sets=["cluster.namespace=foo"])
    json.loads(dashboard_configmap(cfg)["data"]["pas-llm-serving.json"])
    assert _exprs(cfg) and all('namespace="foo"' in e for e in _exprs(cfg))


def test_dashboard_uses_backend_metric_names_and_shared_replica_queries(cfg):
    exprs = " ".join(_exprs(cfg))
    for name in get_backend(cfg).metric_map.values():
        assert name in exprs
    for key in ("desired", "holding", "ready", "draining"):
        assert replica_queries(cfg)[key] in exprs


def test_dashboard_panels_never_overlap(cfg):
    cells = set()
    for p in dashboard(cfg)["panels"]:
        g = p["gridPos"]
        assert g["x"] + g["w"] <= 24
        mine = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert not mine & cells, p["title"]
        cells |= mine


# ---------------------------------------------------------------- cluster drift

def test_cluster_drift_detects_an_unmapped_port(cfg, monkeypatch):
    from pas.deploy import cluster

    node = kind_config(cfg)["nodes"][0]
    inspect = [{
        "HostConfig": {"PortBindings": {
            f"{m['containerPort']}/tcp": [{"HostIp": m["listenAddress"], "HostPort": str(m["hostPort"])}]
            for m in node["extraPortMappings"]}},
        "Mounts": [{"Source": m["hostPath"], "Destination": m["containerPath"]} for m in node["extraMounts"]],
        "Config": {"Image": "kindest/node:v1.37.0"},
    }]
    fake = subprocess.CompletedProcess([], 0, stdout=json.dumps(inspect), stderr="")
    monkeypatch.setattr(cluster, "run", lambda *a, **k: fake)
    assert cluster.cluster_drift(cfg) == []
    drift = cluster.cluster_drift(load_config(sets=["cluster.grafana_host_port=3001"]))
    assert len(drift) == 1 and "3001" in drift[0]
