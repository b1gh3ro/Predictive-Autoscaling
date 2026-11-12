"""Kubernetes autoscalers (pas.deploy.autoscalers, ops) and the reaction profiler's analysis, without a cluster."""

import subprocess

import pytest

from pas.config import load_config
from pas.deploy import ops
from pas.deploy.autoscalers import autoscaler_manifest, hpa_name
from pas.deploy.manifests import APP, llm_manifests
from pas.deploy.monitoring import PROMETHEUS_IN_CLUSTER, requests_in_system_query
from pas.profiling import reaction
from pas.util import PasError


def _cfg(policy, *sets):
    return load_config(sets=[f"autoscaler.policy={policy}", *sets])


def test_keda_scales_the_deployment_on_requests_in_the_system():
    cfg = _cfg("keda", "autoscaler.params.keda.target_per_replica=2.5", "cluster.max_replicas=3")
    so = autoscaler_manifest(cfg)
    deployment = next(o for o in llm_manifests(cfg) if o["kind"] == "Deployment")
    assert so["kind"] == "ScaledObject" and so["spec"]["scaleTargetRef"]["name"] == deployment["metadata"]["name"]
    assert (so["spec"]["minReplicaCount"], so["spec"]["maxReplicaCount"]) == (1, 3)
    trigger = so["spec"]["triggers"][0]
    assert trigger["metricType"] == "AverageValue"
    assert trigger["metadata"] == {"serverAddress": PROMETHEUS_IN_CLUSTER, "query": requests_in_system_query(cfg),
                                   "threshold": "2.5"}   # strings: KEDA rejects numbers here
    assert hpa_name(cfg) == f"keda-hpa-{APP}"


def test_hpa_cpu_targets_utilization_and_both_carry_the_configured_windows():
    cfg = _cfg("hpa_cpu", "autoscaler.params.hpa_cpu.scale_down_window_s=60")
    hpa = autoscaler_manifest(cfg)
    assert hpa["spec"]["metrics"][0]["resource"]["target"] == {"type": "Utilization", "averageUtilization": 70}
    assert hpa["spec"]["behavior"]["scaleDown"]["stabilizationWindowSeconds"] == 60
    assert hpa["spec"]["behavior"]["scaleUp"]["stabilizationWindowSeconds"] == 0
    assert hpa_name(cfg) == APP
    keda = autoscaler_manifest(_cfg("keda"))
    assert keda["spec"]["advanced"]["horizontalPodAutoscalerConfig"]["behavior"]["scaleDown"][
        "stabilizationWindowSeconds"] == 300


def test_static_has_no_autoscaler_object(cfg):
    with pytest.raises(ValueError):
        autoscaler_manifest(cfg)


def test_remove_autoscalers_skips_scaledobjects_without_keda(cfg, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if "crd" in cmd else 0, "", "")

    monkeypatch.setattr(ops, "run", fake_run)
    ops.remove_autoscalers(cfg)
    assert all("--context" in c for c in calls)
    assert [c for c in calls if "delete" in c] == [ops.kubectl(cfg, "-n", "llm", "delete", "hpa", "--all",
                                                               "--ignore-not-found")]


def test_restore_removes_autoscalers_before_touching_the_replicas(monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "remove_autoscalers", lambda cfg: calls.append("remove"))
    monkeypatch.setattr(ops, "apply_model_server", lambda cfg: calls.append("apply"))
    monkeypatch.setattr(ops, "scale", lambda cfg, n: calls.append(f"scale {n}"))
    ops.restore_base_config()
    assert calls == ["remove", "apply", "scale 1"]


# ---------------------------------------------------------------- reaction profiler: reading the cluster

def test_quantities_and_hpa_metrics_are_parsed():
    assert reaction.quantity("2667m") == pytest.approx(2.667) and reaction.quantity("3") == 3.0
    external = {"currentMetrics": [{"type": "External", "external": {"current": {"averageValue": "1500m"}}}]}
    resource = {"currentMetrics": [{"type": "Resource", "resource": {"current": {"averageUtilization": 96}}}]}
    assert reaction.hpa_metric(external) == 1.5 and reaction.hpa_metric(resource) == 96.0
    assert reaction.hpa_metric({}) is None   # not read yet


def test_snapshot_keeps_our_objects_only():
    pod = {"kind": "Pod", "metadata": {"name": "a", "labels": {"app": APP}},
           "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    draining = {**pod, "metadata": {**pod["metadata"], "name": "b", "deletionTimestamp": "t"}}
    items = [{"kind": "HorizontalPodAutoscaler", "metadata": {"name": "other"}, "status": {"desiredReplicas": 9}},
             {"kind": "HorizontalPodAutoscaler", "metadata": {"name": APP},
              "status": {"desiredReplicas": 3, "currentReplicas": 1}},
             {"kind": "Deployment", "metadata": {"name": APP}, "spec": {"replicas": 3}},
             pod, draining, {**pod, "metadata": {"name": "c", "labels": {"app": "x"}}}]
    s = reaction.snapshot(items, APP)
    assert (s["hpa_desired"], s["hpa_current"], s["spec_replicas"]) == (3, 1, 3)
    assert s["pods"] == {"a": {"ready": True, "deleting": False}, "b": {"ready": False, "deleting": True}}


# ---------------------------------------------------------------- reaction profiler: analysis

def _snap(t, desired, pods):
    """pods: {name: "r" (ready) | "s" (starting) | "d" (deleting)}"""
    return {"mono": t, "hpa_desired": desired,
            "pods": {n: {"ready": c == "r", "deleting": c == "d"} for n, c in pods.items()}}


TIMELINE = [
    _snap(0, 1, {"a": "r"}),
    _snap(20, 3, {"a": "r"}),                        # HPA decides
    _snap(21, 3, {"a": "r", "b": "s", "c": "s"}),    # pods exist
    _snap(24, 3, {"a": "r", "b": "r", "c": "s"}),    # first one serves
    _snap(25, 3, {"a": "r", "b": "r", "c": "r"}),    # all serve
    _snap(130, 3, {"a": "r", "b": "r", "c": "r"}),   # load ended at 120
    _snap(435, 1, {"a": "r", "b": "r", "c": "r"}),   # HPA wants fewer
    _snap(436, 1, {"a": "r", "b": "d", "c": "d"}),
    _snap(441, 1, {"a": "r", "c": "d"}),
    _snap(445, 1, {"a": "r"}),                       # back at min
]


def test_milestones_and_delays_follow_the_timeline():
    m = reaction.milestones(TIMELINE, load_start=0, load_end=120, min_replicas=1)
    assert m == {"peak_desired": 3, "decision_up": 20, "pod_created": 21, "pod_ready": 24, "all_ready": 25,
                 "last_up": 20, "decision_down": 435, "deletion": 436, "back_to_min": 445}
    d = reaction.delays(m, 0, 120, signal=5)
    assert (d["up_signal_s"], d["up_sync_s"], d["up_decision_s"]) == (5, 15, 20)
    assert (d["up_startup_s"], d["up_reaction_s"], d["up_full_s"]) == (3, 24, 25)
    assert (d["down_decision_s"], d["down_actuation_s"], d["down_total_s"]) == (315, 1, 325)
    assert reaction.drain_times(TIMELINE) == {"b": 5, "c": 9}
    assert d["up_last_after_end_s"] == -100   # the last scale-up came before the load ended


def test_a_scale_up_after_the_load_ended_is_not_mistaken_for_a_scale_down():
    # CPU reaches the HPA late: it wanted 2 when the load ended (at 50) and 3 only afterwards.
    late = [_snap(0, 1, {"a": "r"}), _snap(30, 2, {"a": "r"}), _snap(60, 3, {"a": "r"}), _snap(400, 1, {"a": "r"})]
    m = reaction.milestones(late, load_start=0, load_end=50, min_replicas=1)
    assert (m["last_up"], m["decision_down"]) == (60, 400)
    assert reaction.delays(m, 0, 50)["up_last_after_end_s"] == 10


def test_a_run_that_never_scaled_has_no_scale_milestones():
    flat = [_snap(t, 1, {"a": "r"}) for t in (0, 10, 200)]
    m = reaction.milestones(flat, 0, 120, 1)
    assert m["decision_up"] is m["pod_ready"] is m["decision_down"] is m["back_to_min"] is None
    assert reaction.delays(m, 0, 120)["up_decision_s"] is None   # missing, not 0
    assert reaction.at_min(flat[-1], 1) and not reaction.at_min(TIMELINE[7], 1)


def test_first_above_ignores_points_before_the_load():
    points = [(0, 9.0), (10, 2.0), (11, 4.0), (12, 8.0)]
    assert reaction.first_above(points, after=5, threshold=3.3) == 11
    assert reaction.first_above(points, after=5, threshold=10) is None


def test_reaction_profile_rejects_policies_that_are_not_kubernetes_autoscalers():
    with pytest.raises(PasError, match="static"):
        reaction.profile_reaction(load_config(sets=["profiling.reaction.policies=[keda, static]"]))
