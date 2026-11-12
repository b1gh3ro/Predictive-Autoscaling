# Tests: simulator, policies, forecaster, benchmark report, cluster controller

The unit tests for the simulation side of the project: the discrete-event simulator, the autoscaling
policies it runs, the load forecaster behind the predictive policy, the benchmark and its report, and
the controller that runs the same policies on the real cluster. None of them needs Docker, a cluster or
a model server. Most tests use round numbers (a replica that needs 1 s to its first token, a target of
3 requests per replica) so the expected value can be worked out by hand; the explanations below do that
arithmetic step by step. Everything the simulator produces is simulated, not measured. The shared
fixtures (`cfg`, `burstgpt`, `results_root`) live in `tests/conftest.py`, explained on
[page 09](09-tests-setup-and-cluster.md#testsconftestpy).

## `tests/test_sim.py`

**What it's for.** Tests `pas.sim.engine`: how long one simulated replica takes to serve requests
(alone, together, queued), when a new replica starts to help, what a removed replica does with its
requests, and what all of it costs in replica-seconds. Every benchmark number comes out of this engine,
so each timing rule is pinned with a case small enough to check by hand.

### Lines 1–11: Imports
```python
"""The simulator: one replica's timing, queueing, startup delay, draining and cost."""

import numpy as np
import pytest

from pas.config import load_config
from pas.interfaces import AutoscalingPolicy
from pas.policies import StaticPolicy
from pas.sim.engine import Simulation, demand_series, service_s
from pas.trace import Workload
from pas.util import PasError
```
Imports. `StaticPolicy` is the policy that always wants the same replica count; `Workload` is a trace
window as four fields: arrival times, prompt tokens, output tokens, and the window's duration.
`PasError` is the project's own error type for problems the user can fix.

### Lines 13–16: A replica with round numbers
```python
# A replica with round numbers: 1 s prefill, 0.1 s per token, 2 slots, 50% slowdown per extra request.
SETS = ["sim.replica.prefill_base_s=1", "sim.replica.prefill_s_per_token=0", "sim.replica.tpot_s=0.1",
        "sim.replica.slots=2", "sim.replica.batch_slowdown=0.5", "sim.replica.startup_s=50",
        "sim.replica.startup_jitter_s=0", "slo.mode=fixed", "slo.ttft_ms=2000", "slo.tpot_ms=1000"]
```
Config overrides (`key=value` strings, as `--set` on the command line) that replace the laptop-fitted
replica model with one that is easy to calculate with:
- **Prefill** is 1 s whatever the prompt length (`prefill_s_per_token=0`), and each further output
  token takes 0.1 s. A request with 11 output tokens therefore needs 1 + 10 × 0.1 = 2 s alone (the
  first token comes out of the prefill, so only 10 tokens are decoded after it).
- The replica has 2 slots. `batch_slowdown=0.5` means every extra running request makes all of them
  50% slower: `slowdown(1) = 1`, `slowdown(2) = 1 + 0.5 × (2 − 1) = 1.5`.
- A new replica takes exactly 50 s to start (no jitter, so the tests are exact).
- The SLO is fixed: first token within 2 s, at most 1 s per output token.

### Lines 19–26: Helpers: a workload and one simulation
```python
def workload(times, out_tokens=11, duration=100.0):
    n = len(times)
    return Workload(np.array(times, float), np.full(n, 10), np.full(n, out_tokens), duration)


def simulate(times, policy=None, initial=None, sets=(), **kw):
    cfg = load_config(sets=[*SETS, *sets])
    return Simulation(cfg, policy or StaticPolicy(initial or 1), workload(times, **kw), initial).run()
```
- `workload` builds a trace from a list of arrival times: every request has a 10-token prompt and
  `out_tokens` output tokens, in a window of `duration` seconds (100 by default).
- `simulate` loads the config with `SETS` (plus any extra overrides), runs one simulation and returns
  its `SimResult`. Without a `policy` it uses a static one; `initial` is the number of replicas that
  are already serving at t = 0 (1 if not given).

### Lines 29–37: A policy that changes its mind at a set time
```python
class Scripted(AutoscalingPolicy):
    """Wants `before` replicas until time `at`, then `after`."""
    period_s = 1.0

    def __init__(self, before, after, at):
        self.before, self.after, self.at = before, after, at

    def desired_replicas(self, obs):
        return self.before if obs.now_s < self.at else self.after
```
A test policy: it wants `before` replicas until time `at`, then `after`. `period_s = 1.0` makes the
simulator ask it once per second. The simulator asks for the first time at a random moment within the
first period (a real controller is not synchronized with anything), so a change "at t = 10" is acted on
somewhere between t = 10 and t = 11. That is where the `abs=1.1` tolerances below come from.

### Lines 40–44: One request alone
```python
def test_one_request_alone_takes_its_unloaded_times():
    r = simulate([5.0])
    assert r.ttft_s[0] == pytest.approx(1.0)
    assert r.tpot_s[0] == pytest.approx(0.1)
    assert r.summary["slo_attainment"] == 1.0
```
One request arrives at t = 5 on an idle replica. Its TTFT is the prefill, 1.0 s, and its TPOT is
0.1 s: the unloaded times from `SETS`, with nothing added. Both are inside the SLO, so attainment is
1.0 (100%). If this failed, every other number from the simulator would be off.

### Lines 47–50: Two requests share a replica
```python
def test_two_requests_together_are_each_slowed_down():
    r = simulate([5.0, 5.0])
    assert r.ttft_s == pytest.approx([1.5, 1.5])   # slowdown(2) = 1.5
    assert r.tpot_s == pytest.approx([0.15, 0.15])
```
Two requests arrive together and fill both slots. With 2 running, `slowdown(2) = 1.5`, so each
progresses at 1/1.5 of its speed alone: the 1 s prefill takes 1 × 1.5 = 1.5 s, and each token takes
0.1 × 1.5 = 0.15 s. This is the cost of batching in the model: more requests per replica, each one
slower.

### Lines 53–57: A third request waits for a slot
```python
def test_a_request_beyond_the_slots_waits_for_one():
    r = simulate([5.0, 5.0, 5.0])
    # The first two finish at 5 + 2 s x 1.5 = 8; the third then runs alone: first token at 9.
    assert r.ttft_s[2] == pytest.approx(4.0)
    assert not r.slo_ok[2] and r.slo_ok[:2].all()   # 4 s > the 2 s limit
```
Three requests arrive at t = 5 but the replica has 2 slots, so the third waits in the replica's queue.
- The first two each need 2 s of work at 1.5× slowdown: 2 × 1.5 = 3 s, so they finish at t = 8.
- The third starts at t = 8, alone, and gets its first token after the 1 s prefill, at t = 9.
- Its TTFT is counted from its arrival: 9 − 5 = 4 s. That is over the 2 s limit, so it violates the
  SLO; the first two (TTFT 1.5 s) do not.

Queueing time counts towards TTFT. This is how a replica shortage turns into SLO violations.

### Lines 60–66: The slowdown ends when the other request finishes
```python
def test_a_slowdown_ends_when_the_other_request_finishes():
    r = simulate([0.0, 0.0], out_tokens=11)
    r2 = Simulation(load_config(sets=SETS), StaticPolicy(1),
                    Workload(np.array([0.0, 0.0]), np.array([10, 10]), np.array([11, 21]), 100.0)).run()
    # Both run at 1.5x until the short one ends at 3 s; the long one's last 1 s of work then runs alone.
    assert (r2.ttft_s[1] + r2.tpot_s[1] * 20) == pytest.approx(4.0)
    assert r.summary["tpot_s"]["max"] == pytest.approx(0.15)
```
`r2` runs two requests that arrive together at t = 0 with different lengths: 11 output tokens (2 s of
work alone) and 21 output tokens (1 + 20 × 0.1 = 3 s of work alone).
- Until the short one finishes, both run at 1.5× slowdown. The short one's 2 s of work takes
  2 × 1.5 = 3 s, so it ends at t = 3. By then the long one has also done 2 s of its 3 s of work.
- The long one's last 1 s of work runs alone, at full speed: it ends at t = 4.
- The test rebuilds that end time from the result: TTFT (1.5 s) + TPOT × 20 tokens. The TPOT is
  (4 − 1.5) / 20 = 0.125 s, so the sum is 4.0 s.

If the slowdown were fixed when a request starts, the long request would end at 3 × 1.5 = 4.5 s. The
engine avoids that with one "virtual clock" per replica that runs slower the more requests are running
(module docstring of `sim/engine.py`).

The last line checks `r`, the run from the first line (two equal requests): both have TPOT 0.15 s, so
the maximum in the summary is 0.15. It also shows that the summary statistics are filled in.

### Lines 69–72: A static fleet costs replicas × duration
```python
def test_static_cost_is_replicas_times_duration():
    r = simulate([1.0], initial=3)
    assert r.summary["replica_seconds"] == pytest.approx(300.0)
    assert r.summary["replica_seconds_by_phase"]["starting"] == 0
```
Three replicas held for the whole 100 s window cost 3 × 100 = 300 replica-seconds, whether or not
they serve anything (one request arrives in this run). Nothing was ever starting, so the "starting"
part of the cost is 0. Replica-seconds are the simulator's stand-in for GPU-hours, the cost side of
every comparison.

### Lines 75–81: A new replica costs from the order, serves after startup
```python
def test_a_new_replica_costs_from_the_order_and_serves_after_startup():
    r = simulate([70.0, 70.0, 70.0], policy=Scripted(1, 2, at=10))
    cost = r.summary["replica_seconds_by_phase"]
    assert cost["starting"] == pytest.approx(50, abs=1.1)        # ordered at the first tick after t = 10
    assert r.ttft_s.max() == pytest.approx(1.5)                  # the third request found the new replica
    late = simulate([30.0, 30.0, 30.0], policy=Scripted(1, 2, at=10))
    assert late.ttft_s.max() == pytest.approx(4.0)               # still starting at t = 30: it queued
```
The policy wants 1 replica until t = 10, then 2. The second replica is ordered at the first decision
at or after t = 10 and is ready 50 s later, at about t = 60.
- `cost["starting"]` is the time the new replica existed without serving: 50 s. A replica is paid for
  from the moment it is ordered, not from the moment it is useful. (With `startup_jitter_s=0` the
  value is exactly 50 whenever the order is placed, so the 1.1 s tolerance is wider than needed.)
- Three requests at t = 70 find two ready replicas. The router sends each request to the replica
  with the fewest requests, so they split 2 + 1: the pair gets TTFT 1.5 s (as in the second test), the
  single one 1.0 s. The maximum is 1.5 s, so nobody queued.
- In the `late` run the same three requests arrive at t = 30, when the new replica is still starting.
  All three go to the one ready replica, and the third queues: TTFT 4.0 s, as in the third test.

This is scale-up lateness in miniature: capacity ordered at t = 10 is of no use to a burst at t = 30.

### Lines 84–87: A removed replica drains
```python
def test_a_removed_replica_finishes_its_requests_and_costs_meanwhile():
    r = simulate([19.0, 19.0], policy=Scripted(2, 1, at=20), initial=2, out_tokens=101)
    assert not np.isnan(r.tpot_s).any()                          # both finished: the victim drained
    assert r.summary["replica_seconds_by_phase"]["draining"] == pytest.approx(10, abs=1.1)   # 11 s job, 1 s in
```
Two replicas, one request each, arriving at t = 19. Each request has 101 output tokens: 1 + 100 × 0.1
= 11 s of work, alone on its replica, so it ends at t = 30. At about t = 20 the policy drops to 1
replica, and the simulator removes one while its request is 1 s in.
- Both requests have a TPOT (not NaN), so both finished: the removed replica was drained (it gets no
  new requests but finishes the one it has), not cut off.
- The removed replica keeps costing until its request ends at t = 30. The removal happens between
  t = 20 and t = 21, so the "draining" cost is between 9 and 10 s.

Draining time is one of the waste causes this project studies: a long request pins a replica that the
autoscaler has already given up.

### Lines 90–96: Demand: the ideal concurrency per second
```python
def test_demand_is_the_ideal_concurrency_per_second():
    cfg = load_config(sets=SETS)
    w = workload([0.5, 0.5, 3.25], out_tokens=11, duration=10)   # each takes 2 s alone
    assert service_s(w, cfg.sim.replica) == pytest.approx([2, 2, 2])
    d = demand_series(w, cfg.sim.replica)
    assert d[:6] == pytest.approx([1.0, 2.0, 1.0, 0.75, 1.0, 0.25])
    assert d.sum() == pytest.approx(6.0)                         # three requests x 2 s
```
`demand_series` answers: how many requests would be in the system during each second if every request
were served at once, alone? It depends only on the traffic and the replica's unloaded speed, not on any
autoscaler, so the forecaster is trained on it and the oracle policy looks ahead in it.
- `service_s` is each request's time alone: 2 s for all three.
- Two requests are present from 0.5 to 2.5 s and one from 3.25 to 5.25 s. Element k is the average
  over second k:
  - second 0: two requests for half of it → 2 × 0.5 = 1.0
  - second 1: two requests for all of it → 2.0
  - second 2: two requests for half of it → 1.0
  - second 3: one request from 3.25 on → 0.75
  - second 4: one request → 1.0
  - second 5: one request until 5.25 → 0.25
- The sum is 6.0: three requests × 2 s each. No request-second is lost or counted twice.

### Lines 99–101: Scale to zero is refused
```python
def test_scale_to_zero_is_refused():
    with pytest.raises(PasError, match="min_replicas"):
        simulate([1.0], sets=["cluster.min_replicas=0", "cluster.initial_replicas=0"])
```
With `min_replicas=0` the simulator stops with a `PasError` that names the setting. Its router always
needs a ready replica to send a request to, so it refuses loudly instead of crashing later on the first
arrival. The test asks for `PasError` specifically, so an unrelated error that happens to mention
`min_replicas` would not pass.

### Lines 104–116: The simulator's SLO verdicts equal the SLO model's
```python
def test_simulated_verdicts_equal_the_slo_model():
    """The simulator judges all requests at once with arrays; the result must be SloModel.judge's."""
    from pas.sim.engine import sim_slo

    for sets in ([], ["slo.mode=scaled", "slo.ttft_scale=1.2"]):
        cfg = load_config(sets=[*SETS, *sets])
        w = Workload(np.array([0.0, 0.0, 0.0, 50.0]), np.array([10, 10, 10, 10]), np.array([11, 11, 11, 1]), 100.0)
        r = Simulation(cfg, StaticPolicy(1), w).run()
        slo = sim_slo(cfg)
        for i in range(len(w)):
            tpot = None if np.isnan(r.tpot_s[i]) else float(r.tpot_s[i])
            assert r.slo_ok[i] == slo.judge(10, float(r.ttft_s[i]), tpot)["slo_ok"]
        assert not r.slo_ok.all() and r.slo_ok.any()
```
The simulator decides "met the SLO or not" for all requests at once, with its own array formulas
(fast for millions of requests). `SloModel.judge` (`slo.py`) is the one definition of "meets the SLO",
used for real replays. This test requires the two to agree request by request, in both SLO modes, so
simulated and measured attainment mean the same thing.

The workload, on one replica with 2 slots: three requests at t = 0 and one at t = 50.
- The first two run together: TTFT 1.5 s, TPOT 0.15 s (second test above).
- The third waits until they finish at t = 3 and gets its first token at t = 4: TTFT 4 s.
- The fourth runs alone and has 1 output token: TTFT 1.0 s and no TPOT (NaN: there is no gap between
  tokens to measure). The loop turns NaN into `None`, which is how `judge` is told "no TPOT".

The two modes:
- Fixed (the `SETS` default): TTFT limit 2 s for everyone → met, met, violated, met.
- Scaled with `ttft_scale=1.2`: the limit is 1.2 × the idle TTFT for the prompt length. The idle TTFT
  of this replica model is 1 s for any prompt, so the limit is 1.2 s → violated, violated, violated,
  met.

The last line makes sure each mode has both verdicts in it. If every request passed (or failed), the
comparison could not tell a correct formula from a wrong one.

## `tests/test_policies.py`

**What it's for.** Tests `pas.policies`: the re-implementation of Kubernetes' HPA rules (for `keda` and
`hpa_cpu`) and our forecast-driven controller (`oracle`, `ewma_ucb`; `predictive` uses the same
controller). A policy sees only an `Observation` and returns a replica count, so each test builds an
observation by hand and checks the answer. The HPA rules are described under
[HPA](00-index.md#concepts-explained-once-here-pages-link-back).

### Lines 1–15: Imports
```python
"""The policies: Kubernetes' HPA rules, and our forecast-driven controller."""

import pytest

from pas.config import load_config
from pas.interfaces import Observation, ReplicaPhase, ReplicaState
from pas.policies import (
    EwmaUcbPolicy,
    HpaCpuPolicy,
    KedaPolicy,
    OraclePolicy,
    StaticPolicy,
    build_policy,
)
from pas.util import PasError
```
Imports: the policy classes, `build_policy` (config → policy object), and the pieces of an `Observation`.

### Lines 18–26: Helpers: an observation and a policy
```python
def obs(now=0.0, ready=1, starting=0, in_system=0, utilization=None, **extra):
    replicas = tuple(ReplicaState(str(i), ReplicaPhase.READY if i < ready else ReplicaPhase.STARTING, 0.0)
                     for i in range(ready + starting))
    return Observation(now, replicas, extra={"in_system": in_system, "scrape_s": now,
                                             "utilization": utilization or {}, **extra})


def policy(name, *sets):
    return build_policy(load_config(sets=[f"autoscaler.policy={name}", *sets]))
```
- `obs` builds what a policy sees at time `now`: `ready` replicas that serve and `starting` replicas
  that don't yet, the requests in the system (`in_system`), and per-replica CPU `utilization`. Extra
  keyword arguments (such as `future_peak`) go into `extra` as they are. `scrape_s` is the time of the
  metric sample; here it equals `now`.
- `policy` builds the named policy from the base config, with optional overrides.

### Lines 29–35: Every policy name builds its class
```python
def test_build_policy_returns_each_kind():
    assert isinstance(policy("static"), StaticPolicy)
    assert isinstance(policy("keda"), KedaPolicy)
    assert isinstance(policy("hpa_cpu"), HpaCpuPolicy)
    assert isinstance(policy("ewma_ucb"), EwmaUcbPolicy)
    assert isinstance(policy("oracle"), OraclePolicy)
    assert policy("keda").period_s == 15 and policy("oracle").period_s == 5
```
`build_policy` returns the right class for each `autoscaler.policy`. The last line checks how often
each kind decides: the HPA policies every 15 s (`sim.hpa_sync_s`, Kubernetes' sync period), our
controller every 5 s (`control_period_s`). `predictive` is not built here because it needs a trained
model file; `tests/test_forecast.py` covers loading one.

### Lines 38–45: KEDA: size for the load in the system, within a tolerance
```python
def test_keda_sizes_for_the_load_in_the_system():
    p = policy("keda")                                   # target 3 per replica
    assert p.desired_replicas(obs(ready=1, in_system=7)) == 3
    assert p.desired_replicas(obs(ready=2, in_system=6)) == 2


def test_keda_ignores_a_ratio_within_the_tolerance():
    assert policy("keda").desired_replicas(obs(ready=3, in_system=9.8)) == 3   # 9.8 / (3 x 3) = 1.09
```
The KEDA policy wants one replica per 3 requests in the system (`target_per_replica: 3`).
- 7 requests on 1 replica: ceil(7 / 3) = 3 replicas.
- 6 requests on 2 replicas: 6 / (3 × 2) = 1.0, exactly on target, so it stays at 2.
- 9.8 requests on 3 replicas: the ratio is 9.8 / 9 = 1.09. Plain rounding up would give
  ceil(9.8 / 3) = 4, but Kubernetes ignores ratios within 10% of 1, so the answer stays 3. The
  tolerance stops the replica count from flapping when the load sits near a boundary.

### Lines 48–51: Scale-up rate limit
```python
def test_hpa_scale_up_is_limited_to_double_or_plus_four():
    p = policy("keda")
    assert p.desired_replicas(obs(ready=1, in_system=300)) == 5      # 1 + 4
    assert p.desired_replicas(obs(ready=10, in_system=300)) == 20    # 2 x 10
```
With 300 requests in the system the raw recommendation is ceil(300 / 3) = 100 replicas. Kubernetes
allows, per decision, at most double the current count or 4 more, whichever is larger:
- from 1 replica: max(2 × 1, 1 + 4) = 5;
- from 10 replicas: max(2 × 10, 10 + 4) = 20.

So even a perfect signal needs several 15 s rounds to reach a large fleet. This is part of the reactive
baseline's lateness.

### Lines 54–59: Scale-down waits for the stabilization window
```python
def test_hpa_scales_down_only_after_the_window():
    p = policy("keda")                                   # 300 s scale-down window
    assert p.desired_replicas(obs(0, ready=1, in_system=9)) == 3
    assert p.desired_replicas(obs(15, ready=3, in_system=0)) == 3    # the recommendation of t = 0 still counts
    assert p.desired_replicas(obs(299, ready=3, in_system=0)) == 3
    assert p.desired_replicas(obs(316, ready=3, in_system=0)) == 1
```
The policy remembers every recommendation for 300 s and never goes below the highest one in that time.
- t = 0: 9 requests on 1 replica → 3.
- t = 15: the load is gone (the raw recommendation is the minimum, 1), but the 3 from t = 0 is still
  in the window → 3.
- t = 299: the same.
- t = 316: everything older than 316 − 300 = 16 s has left the window. Only recommendations of 1
  remain → 1.

Replicas are therefore held for about 5 minutes after the load is gone. This is the "scale-down lag"
cause of waste, and it is by design: it protects against a load that comes straight back.

### Lines 62–68: CPU HPA: utilization, and replicas still starting
```python
def test_cpu_hpa_follows_utilization_and_waits_for_starting_replicas():
    p = policy("hpa_cpu")                                # target 70%
    assert p.desired_replicas(obs(ready=1, utilization={"0": 0.98})) == 2          # ceil(0.98 / 0.7)
    assert p.desired_replicas(obs(ready=1, utilization={"0": 0.72})) == 1          # within the tolerance
    # One replica at 98% with one more already starting: (0.98 + 0) / 2 is under the target.
    assert p.desired_replicas(obs(ready=1, starting=1, utilization={"0": 0.98})) == 2
    assert p.desired_replicas(obs(ready=1)) == 1                                   # no data: no change
```
The CPU policy targets 70% utilization.
- One replica at 98%: the ratio is 0.98 / 0.7 = 1.4, so ceil(1.4 × 1) = 2 replicas.
- One replica at 72%: 0.72 / 0.7 = 1.03, within the 10% tolerance → 1.
- One replica at 98% and one more already starting (so the current count is 2): a starting replica
  counts as using 0%, so the average is (0.98 + 0) / 2 = 0.49, under the target. The answer stays 2.
  Without this rule the policy would compute ceil(1.4 × 2) = 3 and order a further replica at every
  decision while the first new one is still starting.
- No utilization data: keep the current count.

### Lines 71–76: Oracle: the future peak, never below the present
```python
def test_oracle_provisions_for_the_future_peak_and_never_below_the_present():
    p = policy("oracle")                                 # target 3
    assert p.desired_replicas(obs(in_system=1, future_peak=10.0)) == 4
    assert p.desired_replicas(obs(10, in_system=13, future_peak=0.0)) == 5
    with pytest.raises(PasError, match="simulator"):
        policy("oracle").desired_replicas(obs())
```
The oracle is our controller with a perfect forecast: the simulator hands it `future_peak`, the true
highest demand of the coming horizon.
- 1 request in the system now, a peak of 10 ahead: ceil(10 / 3) = 4. It provisions for what is coming.
- 13 in the system now, a peak of 0 ahead: ceil(13 / 3) = 5. The forecast is never allowed to pull the
  answer below what the present load needs, so a wrong forecast can't make the controller worse than a
  reactive one.
- An observation without `future_peak` (the real cluster has no future to hand out) raises a clear
  `PasError`.

### Lines 79–83: Our controller holds replicas for its window
```python
def test_forecast_controller_holds_replicas_for_its_window():
    p = policy("oracle")                                 # 60 s scale-down window
    assert p.desired_replicas(obs(0, future_peak=9.0)) == 3
    assert p.desired_replicas(obs(30, future_peak=0.0)) == 3
    assert p.desired_replicas(obs(61, future_peak=0.0)) == 1
```
The forecast controller also has a scale-down window, but a short one (60 s).
- t = 0: a peak of 9 → 3 replicas.
- t = 30: the peak ahead is 0, but the 3 from t = 0 is still in the window → 3.
- t = 61: recommendations older than 61 − 60 = 1 s have left the window → 1.

A replica removed now takes a full startup time to get back, so the controller waits a little, but
far less than the HPA's 300 s.

### Lines 86–95: EWMA-UCB: headroom for spread and for trend
```python
def test_ewma_ucb_adds_headroom_for_spread_and_trend():
    flat, noisy = policy("ewma_ucb", "autoscaler.params.ewma_ucb.k=0"), policy("ewma_ucb")
    for t, x in enumerate([0, 12, 0, 12, 0, 12]):
        low = flat.desired_replicas(obs(float(5 * t), in_system=x))
        high = noisy.desired_replicas(obs(float(5 * t), in_system=x))
    assert high > low
    rising = policy("ewma_ucb", "autoscaler.params.ewma_ucb.k=0")
    for t in range(6):
        up = rising.desired_replicas(obs(float(5 * t), in_system=3 * t))
    assert up > 5                                        # above ceil(15 / 3): the trend is extrapolated
```
`ewma_ucb` forecasts without a trained model: forecast = smoothed level + trend × steps ahead + k ×
smoothed deviation. Level, trend and deviation are exponentially weighted moving averages (each new
sample counts 30%, `alpha: 0.3`); the horizon is 60 s / 5 s per sample = 12 steps ahead.
- First part: a load that jumps between 0 and 12. `flat` has k = 0 (no headroom for spread), `noisy`
  the default k = 2. After the six samples the smoothed level is 6.2 and the smoothed deviation is also
  6.2. With k = 2 the forecast is 2 × 6.2 = 12.5 requests higher, which is about 4 more replicas at
  3 per replica (11 against 7 in this run). The test only asserts `high > low`: the noisier the load,
  the more spare capacity k buys.
- Second part: a load that rises steadily, 0, 3, ..., 15, with k = 0. A reactive policy would want
  ceil(15 / 3) = 5 at the end. The smoothed level lags behind the load (9.2), but the trend (about
  1.7 per sample) is extended 12 steps ahead: 9.2 + 1.7 × 12 = 30 requests → 11 replicas (the exact
  values are 9.18, 1.74 and 30.05). The test asserts more than 5: the policy orders capacity for where
  the load is heading.

### Lines 98–100: The simulated HPA refuses a scale-up window
```python
def test_simulated_hpa_refuses_a_scale_up_window():
    with pytest.raises(PasError, match="scale-up stabilization"):
        policy("keda", "autoscaler.params.keda.scale_up_window_s=30")
```
Kubernetes' HPA can also delay scale-up with a stabilization window (`scale_up_window_s`; the default
is 0). The simulator's re-implementation has no such window. Building the policy with a non-zero value
therefore raises a `PasError`, instead of accepting a setting that would then be ignored: the
results would be labelled with a window that was never applied.

### Lines 103–105: A quantile without a model is refused
```python
def test_a_quantile_without_a_model_is_refused_when_the_config_loads():
    with pytest.raises(PasError, match="has no model"):
        load_config(sets=["autoscaler.params.predictive.quantile=0.85"])
```
`pas forecast train` fits one model per entry of `forecast.quantiles` (0.5, 0.7, 0.8, 0.9, 0.95, 0.98,
0.99), and the predictive policy can only use one of those. 0.85 is a valid number for the schema
(between 0 and 1) but has no model. `plugins.validate_plugins` refuses it while the config loads:
the test calls only `load_config`, builds no policy and selects no policy (the default is `static`).
So the mistake is reported at once and for an unselected block too, not later as a missing model file
in the middle of a benchmark.

## `tests/test_forecast.py`

**What it's for.** Tests `pas.forecast`: the history "grid" the features are computed from, the
training target, the features themselves, the fast tree predictor, the scores, and training plus loading
of a model. The most important test checks that the running controller computes exactly the features
the model was trained on. If the two differed, the model would be used on inputs it never saw, and
nothing would crash: the forecasts would just be worse.

### Lines 1–11: Imports
```python
"""The forecaster: features, the target, scoring, and the two routes that must agree."""

import numpy as np
import pytest

from pas import forecast
from pas.config import load_config
from pas.interfaces import Observation
from pas.sim.engine import demand_series
from pas.trace import Workload
from pas.util import PasError
```
Imports. `demand_series` is the simulator's ideal concurrency, which the training target is built from.

### Lines 14–18: A random workload
```python
@pytest.fixture
def workload():
    rng = np.random.default_rng(0)
    t = np.sort(rng.uniform(0, 3000, 900))
    return Workload(t, rng.integers(1, 2000, 900), rng.integers(1, 400, 900), 3600.0)
```
A fixture: 900 requests at random times in the first 3000 s of a one-hour window, with random prompt
lengths (1–1999 tokens) and output lengths (1–399 tokens). The fixed seed makes it the same in every
run. The last 600 s are empty, so every request has finished by the end of the window.

### Lines 21–26: The grid counts arrivals and ideal completions
```python
def test_grid_counts_arrivals_and_ideal_completions(cfg, workload):
    g = forecast.offline_grid(workload, cfg)
    assert g["requests"][-1] == 900 and g["completed"][-1] == 900
    assert g["prompt_tokens"][-1] == workload.input_tokens.sum()
    assert g["generation_tokens"][-1] == workload.output_tokens.sum()
    assert (g["in_system"] >= 0).all() and g["in_system"][-1] == 0
```
`offline_grid` is the history a controller would have recorded at every scrape (every 5 s) if each
request had been served at once, alone: four counters that only ever grow (requests arrived, their
prompt tokens, requests completed, their output tokens) and the number of requests in the system.
- At the last scrape all 900 requests have arrived and completed, and the token counters equal the
  trace's totals: nothing is lost or counted twice.
- Requests in the system (arrived − completed) is never negative and ends at 0.

### Lines 29–34: The target looks only forward
```python
def test_peak_ahead_looks_only_forward(cfg):
    demand = np.zeros(300)
    demand[100] = 7
    y = forecast.peak_ahead(demand, cfg)                 # horizon 60 s, one value per 5 s
    assert y[9] == 7 and y[20] == 7                      # from t = 45, second 100 is within the next 60 s
    assert y[8] == 0 and y[21] == 0                      # at t = 40 it is still out of sight; at 105 it is past
```
`peak_ahead` is the training target: for every scrape time t, the highest demand in the 60 s from t on
(`forecast.horizon_s`). The test puts one spike of 7 at second 100 into an otherwise empty series.
There is one value per 5 s scrape, so `y[k]` belongs to t = 5k and covers seconds 5k to 5k + 59.
- `y[9]` (t = 45) covers seconds 45–104 and `y[20]` (t = 100) covers 100–159: both contain second
  100, so both are 7.
- `y[8]` (t = 40) covers 40–99: the spike is still out of sight. `y[21]` (t = 105) starts after it.
  Both are 0.

If the window reached backwards, the model would be trained to "forecast" spikes that are already
over, and its test scores would look better than it could ever do live.

### Lines 37–58: The running controller computes the training features
```python
@pytest.mark.parametrize("variant", list(forecast.VARIANTS))
def test_the_running_controller_computes_the_training_features(cfg, workload, variant, monkeypatch):
    """Feed the offline history to a Forecaster one scrape at a time: every row it builds must
    equal the row `features` computes for training."""
    g = forecast.offline_grid(workload, cfg)
    expected = forecast.features(g, np.arange(len(g["requests"])), cfg, variant)
    seen = []

    class Spy:
        def predict_one(self, row):
            seen.append(row)
            return 0.0

    f = forecast.Forecaster.__new__(forecast.Forecaster)
    monkeypatch.setattr(forecast, "FastTrees", lambda model: Spy())
    f.__init__(cfg, variant, None)
    for k in range(len(g["requests"])):
        counters = {key: int(g[key][k]) for key in forecast.COUNTERS}
        prediction = f.observe_and_predict(Observation(k * 5.0, (), extra={
            "scrape_s": k * 5.0, "counters": counters, "in_system": int(g["in_system"][k])}))
        assert prediction == g["in_system"][k]           # ratio 0 -> "as now"
    np.testing.assert_allclose(np.array(seen), expected, equal_nan=True)
```
The same feature formulas are used in two ways: `features` computes whole columns with numpy for
training, and `Forecaster.observe_and_predict` computes one row from the history it keeps, once per
scrape, in plain Python. This test feeds the offline history to a `Forecaster` one scrape at a time
and requires that every row it builds equals the training row. It runs once per feature set
(`rate`, `rate_length`).
- `expected` is the training route: one row per grid index.
- `Spy` stands in for the fitted model. It records each row it is asked about and returns 0.0.
- A `Forecaster` normally wraps a fitted model in `FastTrees`. Here `FastTrees` is replaced so the
  forecaster gets the `Spy` instead, and no model has to be trained. (`__new__` creates the object
  without initializing it; `__init__` is then called by hand after the replacement.)
- The loop builds one `Observation` per scrape, with the counters and the in-system count the grid has
  at that time, as the simulator or the cluster controller would.
- The model predicts a ratio in log form: forecast = (load now + 1) × e^ratio − 1. The Spy's 0.0
  gives e^0 = 1, so the forecast must equal the load now. That checks the conversion from the model's
  output back to requests.
- Last, all recorded rows equal `expected`. `equal_nan=True` because some features are NaN
  ("unknown") on both routes, for example the mean output length when no request finished in the window.

The grid has 721 scrapes but the forecaster keeps only the 181 it needs for its longest window (900 s),
so the test also covers the dropping of old history.

### Lines 61–66: Length features are extra columns
```python
def test_length_features_are_extra_columns(cfg, workload):
    g = forecast.offline_grid(workload, cfg)
    idx = np.arange(50)
    rate, both = (forecast.features(g, idx, cfg, v) for v in ("rate", "rate_length"))
    assert both.shape[1] > rate.shape[1]
    np.testing.assert_array_equal(both[:, :rate.shape[1]], rate)
```
The `rate_length` feature set is the `rate` set plus the sequence-length columns, appended on the
right: the first columns of `both` are exactly `rate`. This makes the comparison of the two models
fair: any difference between them comes from the added columns alone.

### Lines 69–78: The fast tree walker equals scikit-learn
```python
def test_fast_trees_equal_scikit_learn():
    from sklearn.ensemble import HistGradientBoostingRegressor

    rng = np.random.default_rng(1)
    x = rng.normal(size=(2000, 6))
    x[::9, 2] = np.nan
    model = HistGradientBoostingRegressor(loss="quantile", quantile=0.9, max_iter=30).fit(
        x, x[:, 0] * np.nan_to_num(x[:, 2]) + rng.normal(size=2000))
    fast = forecast.FastTrees(model)
    np.testing.assert_allclose([fast.predict_one(row) for row in x[:200]], model.predict(x[:200]))
```
`FastTrees` re-implements the model's prediction for one row, because scikit-learn's own `predict` is
slow for single rows and the controller asks once per scrape. A re-implementation must give the same
numbers. The test trains a small quantile model on random data, with every 9th value of one column
missing (NaN) so the missing-value branch of the trees is used, and compares 200 single-row predictions
with scikit-learn's. `FastTrees` reads scikit-learn's internal arrays, so this test is also what would
catch a scikit-learn upgrade that changes them.

### Lines 81–86: Pinball loss and the scores
```python
def test_pinball_charges_misses_by_the_quantile():
    y = np.array([10.0])
    assert forecast.pinball(y, np.array([8.0]), 0.9) == pytest.approx(1.8)    # under by 2, at 0.9 each
    assert forecast.pinball(y, np.array([12.0]), 0.9) == pytest.approx(0.2)   # over by 2, at 0.1 each
    s = forecast.score(np.array([1.0, 5.0]), np.array([2.0, 2.0]), 0.5)
    assert s["coverage"] == 0.5 and s["mean_over"] == 0.5 and s["mean_under"] == 1.5
```
The pinball loss charges an under-forecast q per unit and an over-forecast 1 − q per unit. For q = 0.9
and a true value of 10:
- forecast 8: under by 2 → 2 × 0.9 = 1.8;
- forecast 12: over by 2 → 2 × 0.1 = 0.2.

Under-forecasting costs nine times more, which is what pushes a q = 0.9 model to be at or above the
truth about 90% of the time.

`score` with truths [1, 5] and forecasts [2, 2]:
- coverage: the share of forecasts at or above the truth. 2 ≥ 1 yes, 2 ≥ 5 no → 0.5;
- `mean_over`: over by 1 and by 0 → mean 0.5 (capacity ordered but not needed);
- `mean_under`: under by 0 and by 3 → mean 1.5 (load that was not provisioned for).

### Lines 89–106: Train, save, load, and refuse changed settings
```python
def test_train_saves_models_that_load_and_refuse_changed_settings(tmp_path, monkeypatch, workload):
    sets = ["forecast.quantiles=[0.9]", "forecast.max_iter=5", "forecast.train_days=[0, 1]",
            "forecast.test_days=[0, 1]", "forecast.idle_keep_fraction=1"]
    cfg = load_config(sets=sets)
    monkeypatch.setattr(forecast, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(forecast, "load_workload", lambda cfg, start, duration: workload)
    report = forecast.train(cfg)
    assert [m["variant"] for m in report["models"]] == ["rate", "rate_length"]
    assert 0 <= report["models"][0]["coverage"] <= 1 and "0.9" in report["reactive"]
    f = forecast.Forecaster.load(cfg, "rate_length", 0.9)
    assert f.observe_and_predict(Observation(0.0, (), extra={
        "scrape_s": 0.0, "counters": dict.fromkeys(forecast.COUNTERS, 0), "in_system": 0})) > -1
    with pytest.raises(PasError, match="other settings"):
        forecast.Forecaster.load(load_config(sets=[*sets, "sim.replica.tpot_s=0.05"]), "rate", 0.9)
    with pytest.raises(PasError, match="pas forecast train"):
        forecast.Forecaster.load(cfg, "rate", 0.5)
    with pytest.raises(PasError, match="unknown forecaster"):
        forecast.Forecaster.load(cfg, "nope", 0.9)
```
A tiny end-to-end training: one quantile, 5 trees, and the fixture's workload instead of the real trace
(`load_workload` is replaced). `REPO_ROOT` points at a temporary folder, so the model files are written
there and not into the repository. `idle_keep_fraction=1` keeps every training row.
- The report has one model per feature set, in the order `rate`, `rate_length`; a coverage between 0
  and 1; and scores for "reactive" (forecast = load now), the baseline the models are judged against.
  Training and test data are the same workload here, so the scores themselves mean nothing: the test
  checks that training runs, not how good the model is.
- `Forecaster.load` finds the saved model, and a first prediction on an empty system is a number above
  −1. (The formula (load + 1) × e^ratio − 1 can't go lower, so this mainly checks that it runs and does
  not return NaN.)
- With a different replica speed (`tpot_s=0.05`) loading is refused: "fitted with other settings". The
  features and the target depend on the replica model, so an old model would silently give wrong
  forecasts.
- A quantile that was not trained (0.5) says which command to run; an unknown feature set says so.

### Lines 109–111: The simulator's demand feeds the target
```python
def test_demand_feeds_the_target(cfg, workload):
    y = forecast.peak_ahead(demand_series(workload, cfg.sim.replica), cfg)
    assert y.max() > 0 and len(y) >= 3600 // 5
```
The two halves fit together: `demand_series` from the simulator goes into `peak_ahead`, and the result
has load in it and at least one value per 5 s scrape of the hour (720).

## `tests/test_sim_report.py`

**What it's for.** Tests `pas.sim.report` (how benchmark points become a cost-at-equal-SLO table) and
runs one tiny benchmark through `pas.sim.bench` from trace file to charts. The table is the project's
headline comparison of policies, so its three steps (frontier, interpolation, "not reached") are checked
with numbers small enough to verify by hand.

### Lines 1–12: Imports and a benchmark row
```python
"""Benchmark reporting: frontiers and equal-SLO costs; and one tiny end-to-end benchmark."""

import json

import pytest

from pas.sim import bench, report
from pas.util import PasError


def row(family, hours, slo, run=0, role=None):
    return {"family": family, "role": role, "replica_hours": hours, "slo_attainment": slo, "run": run}
```
Imports, and `row`: one benchmark point with only the fields the report reads: the policy family, its
role in the charts (`None` for the table tests below, which need none), its cost in replica-hours, and
its SLO attainment (the share of requests that met the SLO).

### Lines 15–17: The frontier drops beaten points
```python
def test_frontier_drops_points_beaten_on_both_counts():
    rows = [row("a", 100, 0.90), row("a", 120, 0.89), row("a", 150, 0.99), row("a", 100, 0.85)]
    assert [(r["replica_hours"], r["slo_attainment"]) for r in report.frontier(rows)] == [(100, 0.90), (150, 0.99)]
```
A point is beaten if another point of the same family costs no more and attains more. `frontier` keeps
the rest, cheapest first. Of the four points:
- (100 h, 0.90) stays: nothing is cheaper.
- (100 h, 0.85) is beaten by it: same cost, lower attainment.
- (120 h, 0.89) is beaten by it too: costs more, attains less.
- (150 h, 0.99) stays: it costs more but attains more.

What remains is the family's best trade-off curve.

### Lines 20–24: Cost at a level: interpolate, never extrapolate
```python
def test_cost_at_interpolates_and_never_extrapolates():
    front = report.frontier([row("a", 100, 0.96), row("a", 200, 0.98)])
    assert report.cost_at(front, 0.97) == pytest.approx(150)
    assert report.cost_at(front, 0.99) is None           # beyond its best point: no number
    assert report.cost_at(front, 0.95) == 100            # its cheapest point already attains 95%
```
`cost_at` reads the frontier at a chosen attainment level by drawing a straight line between the two
neighbouring points.
- 0.97 is halfway between 0.96 (100 h) and 0.98 (200 h) → 150 h.
- 0.99 is above the family's best point: the answer is `None`. The line is not extended: a made-up
  number in the headline table would be worse than a gap.
- 0.95 is below the cheapest point, which already attains 96% for 100 h. The family does reach 95%, and
  the cheapest known way costs 100 h, so that is the answer. This is an upper bound, not an
  extrapolation: a setting that was not tried might reach 95% for less.

### Lines 27–31: The equal-SLO table and its markdown
```python
def test_equal_slo_table_and_markdown():
    rows = [row("a", 100, 0.96), row("a", 200, 0.99), row("b", 50, 0.5)]
    table = report.equal_slo_table(rows)
    assert table["a"]["97%"] == pytest.approx(133.33, abs=0.01) and table["b"]["99%"] is None
    assert "not reached" in report.markdown(rows) and "| a |" in report.markdown(rows)
```
`equal_slo_table` gives, per family, the cost at 97%, 98% and 99% attainment.
- Family `a` has points (100 h, 0.96) and (200 h, 0.99). 97% is one third of the way from 0.96 to
  0.99, so the cost is 100 + (1/3) × 100 = 133.33 h.
- Family `b` only reaches 50% attainment: its 99% entry is `None`.
- `markdown` turns the table into text: a row for `a`, and "not reached" where there is no number.

### Lines 34–55: One tiny benchmark, end to end
```python
def test_benchmark_runs_every_grid_point_and_reports(burstgpt, results_root, monkeypatch, tmp_path):
    rows = [(t, "ChatGPT", 100, 20) for t in range(0, 600, 3)]
    burstgpt(rows)   # writes the trace file the sets below point at
    sets = ["trace.path=t.csv", "trace.spread_within_second=false", "forecast.test_days=[0, 1]", "sim.workers=1",
            'sim.benchmark=[{name: static, role: keda, policy: static, grid: {replicas: [1, 2]}}, '
            '{name: oracle, role: oracle, policy: oracle, grid: {target_per_replica: [3]}}]']
    from pas.config import load_config

    out = bench.benchmark(load_config(sets=sets), [], sets)
    runs = report.load_runs(out.path)
    assert [(r["family"], r["settings"]) for r in runs] == [
        ("static", {"replicas": 1}), ("static", {"replicas": 2}), ("oracle", {"target_per_replica": 3})]
    assert all(r["simulated"] and r["requests"] == 200 for r in runs)
    assert runs[1]["replica_hours"] == pytest.approx(48)             # 2 replicas x 24 h
    assert (out.path / "timeline_002.npz").exists()
    assert runs[0]["role"] == "keda" and report.by_role(runs) == {"keda": "static", "oracle": "oracle"}
    assert report.timeline_chart(out.path, [runs[0], runs[2]], tmp_path / "t.png").exists()
    assert report.frontier_chart(runs, ["keda", "ours"], "t", tmp_path / "f.png").exists()   # no "ours": skipped
    assert report.nearest(runs, "keda", 0.5)["family"] == "static"
    with pytest.raises(PasError, match="no family with role"):
        report.nearest(runs, "ours", 0.98)
    assert json.loads((out.path / "runs.jsonl").read_text().splitlines()[0])["run"] == 0
```
A whole `pas sim benchmark` on a small synthetic trace.
- The trace: 200 requests, one every 3 s for 10 minutes, each with 100 prompt and 20 output tokens.
  The `burstgpt` fixture writes it as `t.csv` in a temporary folder; `results_root` sends the results
  folder there too.
- The settings: simulate day 0 of the trace (`forecast.test_days=[0, 1]`), in one worker process, with
  two families: `static` with 1 and 2 replicas, and `oracle` with a target of 3 per replica. That is
  three simulations. The static family is given `role: keda`. That is only a label for the charts: a
  cheap family stands in for the KEDA baseline here, and nothing checks that a role fits its policy.
- `runs.jsonl` has the three runs in grid order, each labelled `simulated` and each with all 200
  requests.
- Static with 2 replicas costs 2 × 24 h = 48 replica-hours: the simulated window is the whole day,
  although the traffic lasts 10 minutes. A static fleet pays for idle time.
- Each run's replica timeline is saved (`timeline_002.npz` is the third run, the oracle).
- Roles travel from the config into the results: the first row carries `role: "keda"`, and
  `report.by_role` turns the rows into the map role → family name.
- Both chart functions write a PNG file from the results, and neither is told a color: the timeline
  chart gets benchmark rows, the frontier chart gets role names, and each looks the color up by role.
  The frontier chart is asked for `"keda"` and `"ours"`. No family has the role `ours`, and the chart
  is still written: a missing role is skipped there, so a reduced benchmark can be charted.
- `report.nearest` picks one point of a role's frontier. For `keda` at 50% attainment it returns a
  row of the `static` family (the one with that role). For `ours` it raises a `PasError`: a single
  point was asked for by name, so there is nothing sensible to skip to.
- The first line of `runs.jsonl` is run 0, so the run numbers in the file match the timeline file
  names.

The test checks that the pieces connect (trace → simulations → files → charts), not what the charts
look like.

## `tests/test_controller.py`

**What it's for.** Tests `pas.controller`, which runs the policies of `pas.policies` on the real
cluster: it counts requests where a gateway would, builds the `Observation`, asks the policy, and scales
the Deployment. The call that scales is replaced by a recorder, so no cluster is touched.

### Lines 1–9: Imports
```python
"""The cluster controller: counters, the Observation it builds, and when it scales."""

import time

import pytest

from pas import controller as ctl
from pas.config import load_config
from pas.interfaces import AutoscalingPolicy, ReplicaPhase
```
Imports. The module is imported as `ctl` so the tests can replace its `scale` function. `time` is for
the deadlines in the loop test.

### Lines 12–20: A policy with scripted answers
```python
class Wants(AutoscalingPolicy):
    period_s = 5.0

    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    def desired_replicas(self, obs):
        self.seen.append(obs)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
```
A test policy that returns its answers one after another and then repeats the last one. It also keeps
every `Observation` it was shown. `period_s = 5.0` equals the base config's scrape interval
(`cluster.scrape_interval_s: 5`): the controller refuses any other control period (last test of this
file).

### Lines 23–27: A fixture that records scale calls
```python
@pytest.fixture
def scaled(monkeypatch):
    calls = []
    monkeypatch.setattr(ctl, "scale", lambda cfg, n: calls.append(n))
    return calls
```
Replaces `controller.scale` (which would run `kubectl scale`) with a function that appends the
requested replica count to a list. Tests read the list to see what the controller would have done to
the cluster.

### Lines 30–40: Counters, and the observation built from them
```python
def test_counters_give_requests_in_the_system():
    c = ctl.GatewayCounters()
    c.arrived(100)
    c.arrived(50)
    c.finished(20)
    assert c.read() == {"requests": 2, "prompt_tokens": 150, "completed": 1, "generation_tokens": 20}
    obs = ctl.observation(7.0, c.read(), {"b": {"ready": True, "deleting": True},
                                           "a": {"ready": True, "deleting": False},
                                           "c": {"ready": False, "deleting": False}})
    assert obs.extra["in_system"] == 1 and obs.extra["scrape_s"] == 7.0
    assert [r.phase for r in obs.replicas] == [ReplicaPhase.READY, ReplicaPhase.DRAINING, ReplicaPhase.STARTING]
```
- `GatewayCounters` counts what a gateway in front of the servers would see. Two requests arrive (100
  and 50 prompt tokens) and one finishes (20 output tokens): `requests` 2, `prompt_tokens` 150,
  `completed` 1, `generation_tokens` 20.
- `observation` turns the counters and the pod list into what a policy sees. Requests in the system =
  arrived − completed = 2 − 1 = 1.
- Pods are sorted by name (a, b, c) and each gets a phase: `a` is ready → READY; `b` is ready but
  being deleted → DRAINING (deleting wins over ready: it gets no new traffic); `c` is not ready yet →
  STARTING. The policies count replicas by phase, so the HPA rules behave on the cluster as in the
  simulator.

### Lines 43–49: One step: scale only on change, within the bounds
```python
def test_step_scales_only_on_change_and_within_the_bounds(scaled):
    cfg = load_config()                                  # min 1, max 4
    policy = Wants(3, 3, 99, 0)
    c = ctl.Controller(cfg, policy, ctl.GatewayCounters(), dict)
    decisions = [c.step(float(t))["desired"] for t in range(4)]
    assert decisions == [3, 3, 4, 1]
    assert scaled == [3, 4, 1]                           # the second 3 changed nothing
```
The base config allows 1 to 4 replicas, and the controller starts at the minimum, 1. The policy answers
3, 3, 99, 0. The pod source is `dict`, which returns an empty pod list when called.
- 3: a change from 1 → scale to 3.
- 3 again: no change → no call. Unneeded `kubectl` calls would only add load and noise.
- 99: limited to the maximum, 4 → scale to 4.
- 0: raised to the minimum, 1 → scale to 1.

The decisions are [3, 3, 4, 1] and the cluster was scaled three times: [3, 4, 1].

### Lines 52–75: The loop reports decisions, and stop() raises a policy's error
```python
def test_loop_reports_decisions_and_stop_raises_a_policy_error(scaled):
    cfg = load_config()
    seen = []
    policy = Wants(2)
    c = ctl.Controller(cfg, policy, ctl.GatewayCounters(), dict, on_decision=seen.append)
    policy.period_s = 0.01                               # after the check: the test should not wait 5 s
    c.start()
    deadline = time.monotonic() + 5
    while not seen and time.monotonic() < deadline:
        time.sleep(0.001)
    c.stop()
    assert seen[0]["desired"] == 2 and scaled == [2]

    class Broken(AutoscalingPolicy):
        def desired_replicas(self, obs):
            raise RuntimeError("no forecast")

    Broken.period_s = 5.0
    c = ctl.Controller(cfg, Broken(), ctl.GatewayCounters(), dict)
    c.start()
    while c.error is None and time.monotonic() < deadline:   # let the loop reach its first decision
        time.sleep(0.001)
    with pytest.raises(RuntimeError, match="no forecast"):
        c.stop()
```
- First half: `start()` runs the decision loop in a background thread. The policy's period is set to
  10 ms only after the controller was built (building it checks for 5 s), so the test doesn't wait 5 s
  between decisions. The test waits until the first decision has been reported through `on_decision`,
  checking every millisecond and for at most 5 s, then stops the loop. The decision was 2, and the
  cluster was scaled exactly once: the later rounds also answered 2, which is no change. If the
  deadline passed with no decision, `seen[0]` would fail the test instead of letting it hang.
- Second half: a policy that raises. An exception in a background thread does not reach the main
  program by itself: the thread just ends, and the run would go on with no autoscaler and no error
  message. The controller therefore keeps the exception and `stop()` raises it, so a replay with a broken
  policy fails loudly instead of producing numbers for a fleet that nobody was scaling. Before calling
  `stop()` the test waits until the loop has made its first (failing) decision; without that wait,
  `stop()` could end the loop before it had asked the policy at all, and there would be no error to
  raise. (This wait reuses the deadline of the first half.)

### Lines 78–84: The control period must match the scrape interval
```python
def test_control_period_must_match_the_scrape_interval():
    from pas.util import PasError

    slow = Wants(1)
    slow.period_s = 15.0
    with pytest.raises(PasError, match="control period"):
        ctl.Controller(load_config(), slow, ctl.GatewayCounters(), dict)
```
A policy that decides every 15 s is refused when the scrape interval is 5 s, with a `PasError` that
names the control period. On the cluster each decision reads the counters once, so one decision is one
metric sample. The forecasters count their history in samples that are one scrape interval apart (a
"60 s window" is 12 samples at 5 s). With a 15 s period those 12 samples would cover 180 s, and the
model would get features it was not trained on, without any error.
