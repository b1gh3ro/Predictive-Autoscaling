"""Stage 2 tests: generated Kubernetes objects.

A common silent Kubernetes failure is a label mismatch. A Service whose
selector matches no pods gives "connection refused" with no error anywhere,
and a PodMonitor that matches no pods simply records no data. These tests
guard against that, and check that the cluster container matches the local
docker one.
"""

import json

from pas.backends import get_backend
from pas.config import load_config
from pas.deploy.manifests import kind_config, llm_manifests
from pas.deploy.monitoring import dashboard, dashboard_configmap, helm_values


def _objs(cfg):
    return {o["kind"]: o for o in llm_manifests(cfg)}


def test_selectors_match_pod_labels():
    o = _objs(load_config())
    pod_labels = o["Deployment"]["spec"]["template"]["metadata"]["labels"]
    for sel in (o["Deployment"]["spec"]["selector"]["matchLabels"],
                o["Service"]["spec"]["selector"],
                o["PodMonitor"]["spec"]["selector"]["matchLabels"]):
        assert sel.items() <= pod_labels.items()


def test_container_matches_backend_spec():
    cfg = load_config()
    spec = get_backend(cfg).container_spec()
    c = _objs(cfg)["Deployment"]["spec"]["template"]["spec"]["containers"][0]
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


def test_namespace_applies_first():
    # kubectl apply processes objects in order; the namespace must exist first.
    assert llm_manifests(load_config())[0]["kind"] == "Namespace"


def test_kind_mounts_models_and_binds_localhost_only():
    node = kind_config(load_config())["nodes"][0]
    assert node["extraMounts"][0]["hostPath"].endswith("data/models")
    assert all(m["listenAddress"] == "127.0.0.1" for m in node["extraPortMappings"])


def test_dashboard_is_valid_json_and_scoped_to_namespace():
    cfg = load_config(sets=["cluster.namespace=foo"])
    json.loads(dashboard_configmap(cfg)["data"]["pas-llm-serving.json"])
    exprs = [t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", [])]
    assert exprs and all('namespace="foo"' in e for e in exprs)


def _container(cfg):
    return _objs(cfg)["Deployment"]["spec"]["template"]["spec"]


def test_drain_adds_prestop_hook_and_grace_period():
    pod = _container(load_config(sets=["request_action.params.drain_timeout_s=123"]))
    assert pod["terminationGracePeriodSeconds"] == 123
    script = pod["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1]
    # Waits on the backend's running AND queued metrics.
    assert "llamacpp:requests_processing" in script and "llamacpp:requests_deferred" in script


def test_abort_has_no_hook():
    pod = _container(load_config(sets=["request_action.policy=abort"]))
    assert "lifecycle" not in pod["containers"][0]


def test_unimplemented_action_fails_loudly():
    import pytest
    with pytest.raises(NotImplementedError):
        llm_manifests(load_config(sets=["request_action.policy=migrate"]))


def test_cluster_drift_detects_unmapped_port(monkeypatch):
    import subprocess

    from pas.deploy import cluster

    cfg = load_config()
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


def test_dashboard_uses_backend_metric_names():
    # The dashboard must not hardcode server-specific names: it reads metric_map.
    cfg = load_config()
    exprs = " ".join(t["expr"] for p in dashboard(cfg)["panels"] for t in p.get("targets", []))
    for name in get_backend(cfg).metric_map.values():
        assert name in exprs
