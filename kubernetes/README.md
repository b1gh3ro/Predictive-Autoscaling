# The real cluster

The live demo (`uv run python -m autoscaler demo`) runs against a local Kubernetes cluster
that holds real model servers. This folder documents that cluster; the demo's code is
`autoscaler/cluster.py`.

## What is in the cluster

| Part | What it does |
|---|---|
| kind cluster `pas` (kubectl context `kind-pas`) | Kubernetes running inside Docker on the laptop |
| Deployment `llm-server`, namespace `llm` | The model servers: llama.cpp serving Qwen2.5-0.5B, 4 CPU cores and 4 request slots each. The number of replicas of this Deployment is what every autoscaler changes. |
| Service `llm-server` | One address for all replicas, reachable from the laptop at http://localhost:8000 |
| Prometheus + Grafana | Read every server's metrics every 5 s. Grafana: http://localhost:3000 |
| KEDA + metrics-server | Kubernetes' own autoscalers, the baselines |

`cluster-objects.yaml` is the exact configuration of these objects, for reading.

## Bringing the cluster up

The cluster is created by the testbed this project grew out of (the `predictive-autoscaling`
repository, which also holds the model file the servers load):

    cd ~/predictive-autoscaling
    uv run pas cluster up        # creates or updates everything; safe to run again
    uv run pas cluster status

Docker must be running. After a laptop restart, give the pods a minute or two to come back,
then check with `kubectl --context kind-pas -n llm get pods` (one `llm-server` pod, `1/1 Running`).

## Running the demo

    cd ~/predictive-autoscaling-final
    uv run python -m autoscaler demo                          # our predictive controller, 6 minutes
    uv run python -m autoscaler demo --set policy.name=keda   # Kubernetes' KEDA, for comparison
    uv run python -m autoscaler demo --minutes 3              # shorter

Every 5 seconds it prints one line: the requests in the system, the forecast for the next
minute, how many replicas the controller wants, and the pods that exist. To watch the pods
themselves in a second terminal:

    kubectl --context kind-pas -n llm get pods -w

When the traffic ends it watches the scale-down for a minute, puts the cluster back to one
replica, and saves the timeline to `results/demo_<policy>.json`.

## What the demo shows, and what it does not

It shows the controller working on real Kubernetes: real requests, real model servers, real
pods being started and removed by our code.

It does not show the savings of the simulated benchmark. All replicas of this cluster share
the laptop's one CPU, so adding replicas adds little capacity (measured: 4 replicas deliver
about 1.3 times the output of 1). The measured comparison with KEDA, recorded in
`results/real_cluster/`, found the same latency at 16% more replicas. See
`docs/EXPLAINED.md`, "The real cluster".
