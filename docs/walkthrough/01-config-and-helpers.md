# Configuration and shared helpers

This page covers the four files everything else stands on, in this order: `configs/base.yaml` (every tunable value), `pyproject.toml` (how the Python package is defined and installed), `src/pas/config.py` (how the YAML is loaded, merged, overridden and validated), and `src/pas/util.py` (the user-facing error type, the shell-command helper and the polling helper). Read them in that order: the YAML shows *what* can be configured, `config.py` shows *how* it becomes a typed Python object, and `util.py` holds the small tools the rest of the code uses to talk to Docker, kind, kubectl and Helm.

## `configs/base.yaml`

**What this file is for.** This is the single place where every default value in the project lives: which model to serve, which server image, how many CPU threads, the cluster layout, ports, trace settings, SLOs and which control-plane policies to use. Every experiment starts from this file and changes only what it needs, through override files (`-c FILE`) or `--set key.path=value` on the command line.

**Where it fits.** `src/pas/config.py` loads it first in `load_config()` (via the constant `BASE_CONFIG`), merges overrides on top, and validates the result against the pydantic schema. The validated values are then read by `src/pas/backends/llamacpp.py` (server flags), `src/pas/deploy/manifests.py` (Kubernetes YAML), `src/pas/deploy/monitoring.py` (Prometheus/Grafana settings), `src/pas/deploy/cluster.py` (cluster commands), `src/pas/prom.py` (Prometheus URL), `src/pas/cli.py`, the profilers in `src/pas/profiling/` and `src/pas/results.py` (Stage 3), and the scripts in `scripts/stage2/`. Since Stage 4, `trace:`, `slo:` and `autoscaler:` are also read by `src/pas/trace.py`, `src/pas/slo.py` and `src/pas/replay.py` (page 08). Two sections (victim selection, routing) are declared now but not read by any code yet.

A few YAML basics used throughout: `key: value` is a mapping entry; indentation (spaces, never tabs) nests mappings; `#` starts a comment that runs to the end of the line; unquoted values are typed automatically (`0` is an int, `1.0` a float, `false` a bool, `null` is Python's `None`, anything else a string); `{}` is an empty mapping written inline. This file uses no anchors (`&name` / `*name`, YAML's way of reusing a block), so every value is written out where it applies.

### Lines 1–6: header comment: how configs are layered

```yaml
# Base configuration. Every experiment = this file + one or more override files
# + optional command-line `--set key.path=value` overrides. The fully resolved
# config is saved next to every result, so any run can be reproduced from it.
#
# Fields marked "(Stage N)" exist now so the schema stays stable, but are not
# consumed until that stage.
```
- Lines 1–3 describe the layering rule: base file, then override files, then `--set` overrides, with the fully resolved result meant to be saved next to every result so a run can be reproduced. (Since Stage 3 this holds for the profilers: `RunDir` in `src/pas/results.py` writes the output of `dump_config()` as `config.yaml` into every results folder. `pas config` prints the same YAML.)
- Line 4 is an empty comment line used as a paragraph break.
- Lines 5–6 explain the "(Stage N)" markers you will see below: those fields exist already so that the schema (the list of allowed keys) does not change shape later, even though no code reads them yet.

### Lines 8–14: experiment: run identity

```yaml
experiment:
  name: default
  seed: 0
  results_dir: results          # each run writes results/<timestamp>_<kind>_<name>/ (never overwritten)
  # Refuse to measure on battery: Windows throttles the CPU, which changed
  # TTFT by 3x and TPOT by 1.5x in our tests (NOTES.md, 2026-10-04).
  require_ac_power: true
```
- `experiment:` opens a mapping (a nested group of keys). Everything indented under it belongs to it, so in Python this becomes `cfg.experiment.name` and so on.
- `name: default` is a human label for the run; the comment on line 11 says it becomes part of the results folder name.
- `seed: 0` is the random seed. Fixing it makes random choices repeatable between runs. Since Stage 3 the profilers pass it to `PromptFactory` (`src/pas/prompts.py`), so the synthetic prompts are the same in every run; later it will also fix which requests are sampled from a trace.
- `results_dir: results` is the folder (relative to the repo) where each run writes its own subfolder. `RunDir` in `src/pas/results.py` names it `<timestamp>_<kind>_<name>`, where `kind` says what was measured (for example `startup` or `capacity`), so `ls results/` shows at a glance which folder holds what. The comment states the rule "never overwritten": every run gets a fresh folder (two runs in the same second get a numeric suffix), so old results cannot be clobbered.
- Lines 12–13 give the reason for the next key. On battery, Windows throttles the CPU (runs it slower to save power). The smoke test run on battery (NOTES.md, 2026-10-04) showed 3× worse TTFT and 1.5× worse TPOT than a run on AC power, which is a bigger effect than most things we want to measure.
- `require_ac_power: true` makes every measurement command (`pas profile startup|capacity`) refuse to start on battery: `require_ac_power()` in `src/pas/results.py` asks Windows for the battery status and raises a `PasError` that tells you to plug in. Setting it to `false` (for a quick test) lets the run go ahead; the power source is still recorded in `environment.json` next to the results, so a battery run can always be recognised later.

### Lines 16–21: model: which weights to serve

```yaml
model:
  name: qwen2.5-0.5b-instruct
  # Where to fetch weights from and what file to load.
  hf_repo: Qwen/Qwen2.5-0.5B-Instruct-GGUF
  file: qwen2.5-0.5b-instruct-q4_k_m.gguf
  local_dir: data/models        # on the WSL ext4 disk (fast), gitignored
```
- `model:` groups everything about the language model.
- `name: qwen2.5-0.5b-instruct` is the model name the server announces; `llamacpp.py` passes it as `-a` (alias), and it is also used as a Kubernetes label.
- The comment on line 18 introduces the next two keys.
- `hf_repo` is the Hugging Face repository to download from, and `file` is the exact weights file inside it. GGUF is llama.cpp's file format; `q4_k_m` means the weights are quantized to roughly 4 bits each, which is why a 0.5-billion-parameter model is only ~490 MB. `pas fetch-model` (in `cli.py`) builds the download URL from these two values.
- `local_dir: data/models` is where the file is stored, relative to the repo. The comment explains why: it is on the WSL ext4 disk (fast, see the Environment section of NOTES.md about `/mnt/d` being slow), and it is in `.gitignore` so large weights never enter git.

### Lines 23–32: backend: which model server and which image

```yaml
backend:
  # Which model server implementation to use. Only the backend module knows
  # backend-specific flags, endpoints and metric names; everything else in the
  # repo talks to it through pas.backends.base.ModelServerBackend.
  kind: llamacpp
  local_host_port: 18080        # localhost port of the single `pas serve` replica (--target local)
  # Pinned build (b11382). The plain `:server` tag is rebuilt daily, which would
  # silently change performance between experiments.
  image: ghcr.io/ggml-org/llama.cpp:server-b11382
  port: 8080
```
- `backend:` groups the model-server settings.
- Lines 24–26 state a design rule from README.md ("Backends are swappable"): only the backend module knows server-specific flags and metric names; the rest of the code goes through the abstract class `ModelServerBackend` in `src/pas/backends/base.py`.
- `kind: llamacpp` selects the implementation. `get_backend()` in `src/pas/backends/__init__.py` maps this string to `LlamaCppBackend`; an unknown value raises a `PasError`.
- `local_host_port: 18080` is the port on your laptop (`localhost`) where the single Docker container started by `pas serve` can be reached. `docker run -p 18080:8080` forwards it to the server's port inside the container. Commands that talk to a server take `--target local` (this port) or `--target cluster` (`cluster.llm_host_port`, the Kubernetes Service); `server_url()` in `config.py` turns the target into a URL. The port lives here, not as a command-line option, so every command that talks to the local replica agrees on it.
- Lines 29–30 explain why the image is pinned: the plain `:server` tag is rebuilt every day, so two experiments a week apart could silently run different server code and get different speeds.
- `image: ghcr.io/ggml-org/llama.cpp:server-b11382` is the container image, pinned to build b11382 (the digest is recorded in NOTES.md, Stage 1).
- `port: 8080` is the port the server listens on *inside* its container. Ports on your laptop are configured separately: `local_host_port` above for `pas serve`, and the `*_host_port` keys under `cluster` below.

### Lines 33–43: backend.params: llama.cpp knobs

```yaml
  # Backend-specific knobs. For llama.cpp:
  #   threads   - CPU threads used for generation (one replica's "compute")
  #   parallel  - number of slots = max concurrently decoding requests (batch size cap)
  #   ctx_size  - TOTAL KV-cache tokens, shared/split across slots
  params:
    threads: 4
    parallel: 4
    ctx_size: 10240               # >= parallel x (trace.max_input_tokens + max_output_tokens) = 4 x 2560
    #   cache_prompt - reuse KV of previous prompts (prefix caching). OFF for now:
    #                  synthetic trace prompts would get artificial cache hits.
    cache_prompt: false
```
- Lines 33–36 are documentation for the knobs that follow. `threads` is the CPU threads one replica uses (its share of compute). `parallel` is the number of "slots", meaning how many requests the server decodes together at once (the batch-size cap). `ctx_size` is the total number of tokens the KV cache can hold (the KV cache stores attention keys/values for every token of every active request), shared across all slots.
- `params:` opens a mapping that the main schema deliberately does not type (see `BackendCfg` in `config.py`). Instead the backend validates it with its own schema, `LlamaCppParams` in `src/pas/backends/llamacpp.py`, because each server has different knobs.
- `threads: 4`, `parallel: 4`, `ctx_size: 10240`: 4 threads, 4 slots, 10240 KV tokens. `llamacpp.py` turns these into the flags `-t 4 -tb 4 -np 4 -c 10240`.
- Why 10240 (the comment on the line): during a trace replay up to 4 requests (one per slot) can run at once, and each can hold up to `trace.max_input_tokens + trace.max_output_tokens` = 2048 + 512 = 2560 tokens in the KV cache. 4 x 2560 = 10240, so even the worst case fits. With the earlier 8192, four maximum-size requests at once would run out of KV space and the server would fail or cut short a request, which is a capacity artifact rather than the behaviour we want to measure. The replayer checks this inequality before it starts, through the backend's `kv_capacity_tokens` (page 02), so a later config change that breaks it fails loudly.
- Lines 41–42 explain `cache_prompt` (reusing the KV entries of an earlier prompt that shares a prefix, often called prefix caching) and why it is off: the synthetic prompts used later would share text artificially and get cache hits that real traffic would not.
- `cache_prompt: false` is a YAML boolean; when false, `llamacpp.py` adds `--no-cache-prompt`.

### Lines 45–52: hardware: per-replica resources

```yaml
hardware:
  profile: laptop-cpu           # later: a100-80g, h100-80g, ... (selects capacity/startup profiles)
  cpus_per_replica: 4           # Kubernetes CPU request/limit per model-server pod (Stage 2)
  memory_per_replica: 1Gi
  # Pin the local `pas serve` replica to specific CPUs (docker --cpuset-cpus),
  # e.g. "0-3" or "12-15". null = no pinning. Used to compare performance
  # cores with efficiency cores. Not applied in Kubernetes.
  cpuset: null
```
- `hardware:` groups what each replica gets.
- `profile: laptop-cpu` names the hardware. Since Stage 3 it selects the folder the profilers write their summaries to (`profiles/laptop-cpu/...`, see `profiling:` below); later profiles (A100, H100) will each get their own capacity and startup numbers, as the comment says.
- `cpus_per_replica: 4` is the Kubernetes CPU request and limit for each model-server pod (`manifests.py`), and also `docker run --cpus=4` for `pas serve` (`cli.py`). It matches `threads: 4` so one thread has one CPU.
- `memory_per_replica: 1Gi` is the pod's memory request and limit. `1Gi` is Kubernetes notation for 1 gibibyte (2^30 bytes). YAML reads it as the string `"1Gi"`, which is passed through unchanged. NOTES.md measured ~220 MiB per replica, so 1 GiB leaves headroom.
- Lines 49–51 explain `cpuset`. This laptop's CPU (i9-13900H) has two kinds of cores: fast "performance" cores (P-cores) and slower "efficiency" cores (E-cores). A replica that happens to run on E-cores is slower, which adds noise to every measurement (NOTES.md, Plan adjustments, item 2). A *cpuset* is the list of CPU numbers a process may run on; `docker run --cpuset-cpus=0-3` restricts the container to CPUs 0, 1, 2 and 3. That is different from `--cpus=4`, which only limits *how much* CPU time the container gets, not *which* CPUs.
- `cpuset: null` means no pinning (Linux may move the threads anywhere). A string such as `"0-3"` is passed to `docker run --cpuset-cpus` by `pas serve` in `cli.py`. It is a string, not a number, because cpuset syntax allows ranges and lists (`"0-3,8"`). The comment says it is not applied in Kubernetes: pods are placed by the kubelet, and pinning them would need Kubernetes' CPU manager, which this testbed does not configure.
- Honest caveat (Stage 3): under WSL2 the Linux side does not see which CPU numbers are P-cores and which are E-cores (Windows hides the topology from the virtual machine, and Windows itself schedules the VM's virtual CPUs onto physical cores). So pinning to `"0-3"` here does not guarantee P-cores; a P-core vs E-core comparison with this key is not reliable on this laptop.

### Lines 54–61: cluster: identity and replica counts

```yaml
cluster:
  provider: kind
  name: pas                     # kind cluster name -> kubectl context "kind-pas"
  namespace: llm                # where model-server pods live
  initial_replicas: 1           # replicas when the cluster is (re)deployed
  min_replicas: 1
  max_replicas: 4               # 4 x 4 CPUs = 16 of 20 laptop CPUs; the rest is for k8s, monitoring, replayer
  node_image: null              # kindest/node image; null = kind's default (recorded in NOTES.md)
```
- `cluster:` groups the local Kubernetes settings (Stage 2).
- `provider: kind` names the tool that creates the cluster. kind ("Kubernetes in Docker") runs a whole Kubernetes node as a Docker container. Only kind is supported; nothing switches on this value yet.
- `name: pas` is the kind cluster name. kind names the matching kubectl context `kind-pas`; `ClusterCfg.context` in `config.py` builds that name.
- `namespace: llm` is the Kubernetes namespace (a named folder for objects) where model-server pods are created.
- `initial_replicas: 1` is the Deployment's replica count when `pas cluster up` (re)deploys it (`manifests.py`).
- `min_replicas: 1` and `max_replicas: 4` are bounds for future autoscalers; nothing reads them yet. The comment shows the arithmetic: 4 replicas × 4 CPUs = 16 of the laptop's 20 logical CPUs, leaving 4 for Kubernetes, monitoring and the load generator.
- `node_image: null` is the kindest/node image (the Kubernetes version kind runs). `null` becomes Python `None`, meaning "use kind's default". If set, `cluster.py` checks that an existing cluster uses this image.

### Lines 62–76: cluster: scrape interval, ports, chart version, emulated startup delay

```yaml
  # How often Prometheus reads each model server's /metrics. This bounds how
  # fresh the data any autoscaler or dashboard can see is: a 5 s scrape means
  # a burst is visible at the earliest about 5 s after it starts.
  scrape_interval_s: 5
  # Ports on the laptop (localhost) for reaching services inside the cluster.
  llm_host_port: 8000
  prometheus_host_port: 9090
  grafana_host_port: 3000
  monitoring_chart_version: "91.9.0"   # kube-prometheus-stack Helm chart (pinned)
  # EMULATION, off by default. Each new replica first runs an init container
  # that sleeps this long while already holding its CPUs, the way a GPU replica
  # holds its GPU while loading weights for ~50 s or more. Laptop startup is
  # ~2 s, so without this, scale-up lateness barely exists here. Results with
  # a non-zero value must be labelled as emulated.
  emulated_startup_delay_s: 0
```
- Lines 62–64 explain why the scrape interval matters: Prometheus pulls ("scrapes") each server's `/metrics` endpoint every N seconds, so no dashboard or autoscaler can react to a burst sooner than about one interval after it starts.
- `scrape_interval_s: 5` is that interval in seconds. `manifests.py` writes it into the PodMonitor (`"5s"`), and `monitoring.py` uses it to size PromQL rate windows.
- Line 66 introduces the three port numbers: these are ports on your laptop (`localhost`) that kind forwards into the cluster (`extraPortMappings` in `manifests.py`).
- `llm_host_port: 8000` reaches the model-server Service (try `pas smoke --target cluster`), `prometheus_host_port: 9090` reaches Prometheus (used by `prom.py`), and `grafana_host_port: 3000` reaches Grafana.
- `monitoring_chart_version: "91.9.0"` pins the kube-prometheus-stack Helm chart (a Helm chart is a packaged set of Kubernetes YAML). It is quoted to make sure YAML treats it as a string; `91.9.0` unquoted would also be a string because it is not a valid number, but something like `91.9` would become a float, so quoting version strings is a safe habit. `cluster.py` passes it to `helm upgrade --install --version`.
- Lines 71–75 explain an *emulation*, a deliberate, labelled deviation from reality. On GPUs, a new replica of a 7B model needs ~50 s or more to start (mostly loading weights onto the GPU), and the GPU is already reserved, and paid for, during that time. On this laptop a replica starts in ~2 s, so "the new replica arrived too late for the burst" (scale-up lateness, one of the effects this project studies) would almost never happen. NOTES.md (Plan adjustments, item 3) proposed this option, and Stage 3 adopted it.
- `emulated_startup_delay_s: 0` is that delay in seconds; 0 means off. When it is non-zero, `manifests.py` adds an *init container* to each model-server pod: a container Kubernetes runs to completion before the real containers start. It just sleeps. Because the pod's CPUs are already reserved while it sleeps, the replica costs CPU-time without serving, like a GPU replica loading weights. The startup profiler and `environment.json` record the value, and the comment's rule applies: any result with a non-zero value must be labelled as emulated, because it no longer shows the laptop as it is.

### Lines 78–98: trace: which recorded traffic to replay (Stage 4)

```yaml
trace:                          # which recorded traffic to replay (Stage 4); see src/pas/trace.py
  name: burstgpt
  url: https://github.com/HPMLL/BurstGPT/releases/download/v2.0/BurstGPT_1.csv   # 52 MB
  path: data/traces/BurstGPT_1.csv
  # Default window: day 28, 20 min, 603 requests, 0.50 req/s, peaks of 1.6 req/s over 10 s,
  # inter-arrival CV 3.0. Among the 165 windows of 0.4-0.6 req/s, one of the closest to the
  # whole trace's prompt/output length distribution (none is close: NOTES.md, Stage 4).
  # Burstier alternative: 2550000 (peaks 3.1 req/s, CV 5.4).
  window_start_s: 2406000       # trace seconds; inspect any window with `pas trace stats`
  window_duration_s: 1200       # trace seconds
  time_compression: 1.0         # >1 replays faster than real time, same burst shape
  rate_scale: 1.0               # <1 drops requests at random, >1 adds jittered copies
  duplicate_jitter_s: 1.0       # copies from rate_scale > 1 are shifted by up to this much
  skip_failed: true             # drop rows with 0 response tokens (1.8% of BurstGPT: failed upstream)
  # BurstGPT timestamps are whole seconds: ~half of a window's requests share a second
  # with others. true = spread each uniformly within its second (seeded) instead of
  # sending them at the identical instant, an artifact of rounding, not user behaviour.
  spread_within_second: true
  models: []                    # e.g. [ChatGPT] to keep one model's traffic; [] = all
  max_input_tokens: 2048        # clamp (BurstGPT p99 is ~3400 tokens; 2048 takes ~9.5 s to prefill here)
  max_output_tokens: 512        # clamp (BurstGPT p99 ~1500)
```
- `trace:` groups the settings for replaying a real request trace: a log of when real users sent requests and how long their prompts and answers were. `src/pas/trace.py` reads this section and turns the chosen slice of the log into a list of requests; `pas replay` sends them (page 08).
- `name: burstgpt` names the trace. BurstGPT is a public log of real LLM requests (arrival time, model, prompt tokens, response tokens) collected from a production service over about two months.
- `url:` is where `pas fetch-trace` downloads the CSV from (52 MB), and `path:` is where it is saved, relative to the repository. Keeping the URL in the config (not in the code) follows the one-source-of-truth rule and records exactly which file a result used.
- Lines 82–85 explain why this window was chosen. A *window* is the slice of the trace that gets replayed. Day 28 at 20 minutes holds 603 requests, an average of 0.50 requests/s with bursts of 1.6 requests/s over 10 s. The *inter-arrival CV* (coefficient of variation: standard deviation of the gaps between arrivals divided by their mean) is 3.0; a Poisson process has CV 1, so higher means burstier. Among the 165 windows with a similar average rate, this one's prompt and answer lengths are among the closest to the whole trace's, but none is close, because the request mix changes over the two months (an honest limitation, recorded in NOTES.md). The comment also names a burstier alternative start time.
- `window_start_s: 2406000` and `window_duration_s: 1200` select that slice, in trace seconds (seconds since the first request in the file). `pas trace stats` prints the same statistics for any window, so you can check an alternative before replaying it.
- `time_compression: 1.0`: replay time = trace time divided by this. 2.0 replays 20 minutes of trace in 10 with the same burst shape (every gap halved).
- `rate_scale: 1.0` changes the load while keeping its timing pattern. Below 1, each request is kept with that probability (0.5 keeps about half). Above 1, extra copies are added (2.4 means two copies always and a third with probability 0.4).
- `duplicate_jitter_s: 1.0`: each added copy is shifted by a random 0–1 s, so copies do not arrive at exactly the same instant as the original, which would be an artificial burst no real user creates.
- `skip_failed: true` drops rows whose answer had 0 tokens. These are requests that failed at the original service (1.8 % of BurstGPT); replaying them would ask our server for answers nobody got.
- Lines 92–94 explain the next setting. BurstGPT records arrival times rounded to whole seconds, and in a typical window about half the requests share their second with at least one other request. Replayed literally, those requests would leave at exactly the same instant, a perfectly synchronised burst that no real users produced; it only exists because the timestamps were rounded.
- `spread_within_second: true` moves each request to a uniformly random point inside its recorded second (for example 17 becomes 17.42). The random generator is *seeded* (started from a fixed number, the experiment seed), so the same config always produces the same spread and runs stay repeatable. The arrival pattern at the scale of seconds is unchanged; only the artificial sub-second synchrony is removed.
- `models: []` can keep only some models' traffic (BurstGPT mixes ChatGPT and GPT-4 requests); an empty list keeps all.
- `max_input_tokens: 2048` and `max_output_tokens: 512` *clamp* request sizes: longer requests are cut down to these values (and lengths are at least 1). The comments say why: BurstGPT's 99th-percentile prompt is ~3400 tokens, and a 2048-token prompt already takes ~9.5 s to prefill on this laptop CPU (~200 prompt tokens/s). The replay statistics count how many requests were clamped.

### Lines 100–108: slo: latency targets

```yaml
slo:
  # scaled: TTFT limit = ttft_scale x the TTFT of the same prompt length on an
  #         idle replica (from the capacity profile). Chosen 2026-10-09: on the
  #         laptop CPU, long prompts are slow even unloaded (NOTES.md).
  # fixed:  TTFT limit = ttft_ms for every request.
  mode: scaled
  ttft_scale: 5
  ttft_ms: 2000                 # fixed mode only
  tpot_ms: 100                  # time between output tokens; ~5x the unloaded ~21 ms on the laptop
```
- `slo:` groups the service-level objectives, meaning the latency targets a request must meet to count as "good". `src/pas/slo.py` turns these settings into a limit per request (page 08); the capacity profiler and the replay both use it.
- TTFT (time to first token) is the time from sending a request to receiving the first generated token. Lines 101–104 explain the two ways to set its limit:
  - `scaled`: the limit is `ttft_scale` times what the same prompt length takes on an idle replica. The idle numbers come from the capacity profile (concurrency 1). This was the user's decision on 2026-10-09 after Stage 3 showed that a 1024-token prompt takes ~4.7 s on this CPU with no other load, so the old fixed 2 s target was violated by every long request no matter what an autoscaler did. A limit relative to the unloaded time measures only what an autoscaler can influence: waiting in queues and interference between requests. Serving papers use the same idea ("SLO scale", for example DistServe).
  - `fixed`: one limit, `ttft_ms`, for every request.
- `mode: scaled` picks the scaled rule; `config.py` accepts only the two words `scaled` and `fixed`.
- `ttft_scale: 5`: a request may take up to 5 times its idle TTFT. For a 1024-token prompt (~4.7 s idle) that is ~23 s.
- `ttft_ms: 2000` is used only in fixed mode.
- `tpot_ms: 100` is the time-per-output-token limit (the average gap between generated tokens after the first), the same in both modes. One stream on an idle laptop replica needs ~21 ms per token, so 100 ms is about 5 times that, matching the TTFT rule.

### Lines 110–129: profiling: settings for `pas profile startup|capacity` (Stage 3)

```yaml
profiling:                      # `pas profile startup|capacity` (Stage 3)
  profiles_dir: profiles        # machine-readable results: profiles/<hardware>/<model>.yaml (committed)
  startup:
    runs: 10                    # replicas started per condition; report median and spread, never one run
    drop_page_cache: false      # true: evict the model file from RAM before each start (cold disk read)
    probe_output_tokens: 16     # output length of the first/second request sent to each new replica
  capacity:
    # (input tokens, output tokens) request shapes to profile.
    mixes: [[128, 128], [512, 128], [1024, 64], [128, 512]]
    concurrency: [1, 2, 4, 8]   # closed loop: N clients, each sending back to back
    # Open loop: Poisson arrivals at these fractions of the best closed-loop
    # request rate, to find where p95 TTFT/TPOT cross the SLO.
    rate_fractions: [0.5, 0.75, 0.9, 1.0, 1.2]
    # Each step lasts long enough to collect min_requests_per_step requests
    # (a p95 of 4 requests means nothing), but at least min_step_s and at most
    # max_step_s. Steps cut off by max_step_s are flagged as low-count.
    min_requests_per_step: 30
    min_step_s: 20
    max_step_s: 360              # 30 requests at 0.1 req/s (the slowest shapes at half load) need ~300 s
    settle_s: 3                 # idle gap between steps so one step's queue can't leak into the next
```
- `profiling:` groups the settings of the two Stage 3 measurement tools. A *profile* here means a measured description of one replica on one kind of hardware: how long it takes to start (startup profile) and how much load it can serve within the SLO (capacity profile). Autoscalers and the simulator in later stages read these numbers instead of guessing them.
- `profiles_dir: profiles` is where the short, machine-readable summaries go: `profiles/<hardware.profile>/<model.name>.yaml` (built by `src/pas/profiling/store.py`). Unlike `results/` (raw data, gitignored), this folder is committed, so the numbers travel with the code. Raw measurements still go to `results_dir`.
- `startup:` configures `pas profile startup`, which starts replicas in the cluster one at a time and times each phase.
  - `runs: 10` is how many replicas are started per condition. Startup time is noisy (1.15 to 3.77 s in four Stage 2 runs), so one run means little; the profiler reports the median and the spread.
  - `drop_page_cache: false`. The *page cache* is the part of RAM where Linux keeps recently read file data, so reading the same file again comes from memory instead of disk. A replica started right after another one finds the model file already in RAM ("warm"). `true` asks the kernel to empty this cache before every start (`drop_page_cache()` in `cluster.py`), to measure a "cold" start that reads the weights from disk. Caveat found in Stage 3: on WSL2 this is not a real cold read, because the Linux disk is a virtual-disk file on Windows and Windows keeps its own cache of that file, which Linux cannot drop.
  - `probe_output_tokens: 16` is the length of the two requests sent to each new replica as soon as it is ready. The first request shows the extra cost of the very first request (warm-up); the second shows normal speed. The schema requires at least 2, because TPOT (time between tokens) needs at least two tokens.
- `capacity:` configures `pas profile capacity`, which loads one running replica with more and more requests and records latency and throughput.
  - `mixes` is a list of request shapes, each written as a two-element list `[input tokens, output tokens]`. Short prompts with long answers stress decode; long prompts stress prefill (reading the prompt), which is slow on CPU. YAML's `[a, b]` is an inline list, so this is a list of lists.
  - `concurrency: [1, 2, 4, 8]`: the *closed-loop* part. With concurrency N, N clients each send a request, wait for its answer and immediately send the next, so exactly N requests are in flight. This finds the best throughput (requests per second) of a replica. 8 is above the 4 slots (`parallel: 4`), to show what queueing does.
  - Lines 120–121 introduce the *open-loop* part. Real users do not wait for each other: requests arrive at random times whether or not the server keeps up. A *Poisson* arrival process (random, independent arrivals at a given average rate) models that. The open-loop test is needed because a closed loop can never overload the server (clients slow down with it), so it cannot show where latency blows up.
  - `rate_fractions` are those arrival rates, as fractions of the best closed-loop rate: 50 % up to 120 %. The highest rate at which p95 TTFT and TPOT still meet the `slo:` limits above is the replica's usable capacity.
  - Lines 123–125 explain how long each load step lasts. A p95 (the value 95 % of requests stay below) computed from 4 requests is meaningless, so each step runs until `min_requests_per_step: 30` requests are done, but never shorter than `min_step_s: 20` seconds and never longer than `max_step_s: 360` seconds (the comment explains the number: 30 requests at 0.1 requests/s, the slowest shapes at half load, take about 300 s). A step stopped by the cap is flagged as low-count in the results instead of being trusted silently.
  - `settle_s: 3` is a pause with no load between steps, so requests still queued from one step cannot slow down the start of the next one.

### Lines 131–142: pluggable policies: autoscaler, victim selection, routing

```yaml
autoscaler:                     # how many replicas to run (Stage 4: static; Stage 5-6: autoscalers)
  policy: static                # static | hpa | keda | ewma_ucb | oracle (only static so far)
  params:
    replicas: 2                 # static: this many replicas for the whole replay

victim_selection:               # which replica to remove on scale-down (Stage 5+)
  policy: kubernetes_default
  params: {}

routing:                        # which replica gets a request (Stage 4+)
  policy: kube_service          # plain Service load balancing
  params: {}
```
- These three blocks all have the same shape, `policy:` (which implementation) plus `params:` (its knobs), so `config.py` validates all of them with one class, `PluginCfg`. The interfaces they will select are in `src/pas/interfaces.py`.
- `autoscaler:` decides *how many* replicas to run. `policy: static` means a fixed count, the only policy implemented so far (Stage 4); the comment lists the planned alternatives for Stages 5–6 (`hpa` = Kubernetes Horizontal Pod Autoscaler, `keda` = an event-driven autoscaler, `ewma_ucb` and `oracle` = the project's own policies).
- `params:` with `replicas: 2` is the static policy's only knob: `pas replay` scales the Deployment to 2 replicas and keeps them for the whole replay. `PluginCfg` leaves `params` untyped; `replay.py` checks it with its own strict schema (`StaticParams`), the same pattern as `backend.params`. `{}` (used below) is YAML for an empty mapping.
- `victim_selection:` decides *which* replica to remove on scale-down. `kubernetes_default` means letting Kubernetes pick.
- `routing:` decides which replica gets each request. `kube_service` means the plain Kubernetes Service, which picks a pod at random per connection (NOTES.md Stage 2 shows this produced a 3/3/6 imbalance across 3 pods).
- Of these three, only `autoscaler:` is read by code so far (by `pas replay`); the other two reserve the schema shape (README design rule 3).

### Lines 144–151: request_action: what happens to in-flight requests on scale-down

```yaml
request_action:                 # what happens to in-flight requests on a removed replica
  # drain: wait until the replica is idle, then stop it (keeps paying for it meanwhile)
  # abort: Kubernetes default; llama.cpp stops generating on SIGTERM and hangs until
  #        SIGKILL 30 s later, so running requests are lost (see NOTES.md, Stage 2)
  # replay / migrate: hooks for months 5+
  policy: drain
  params:
    drain_timeout_s: 600        # after this, the pod is killed even if requests are still running
```
- `request_action:` is the third scale-down choice: what to do with requests still running on a replica that is being removed.
- Lines 145–148 document the options. `drain` waits until the replica is idle, then stops it (you keep paying for the replica while it drains). `abort` is the Kubernetes default: the pod gets SIGTERM (a "please stop" signal). llama.cpp then stops generating but keeps its connections open until Kubernetes force-kills it (SIGKILL) 30 s later, so running requests are lost after a 30 s freeze (measured in Stage 2). `replay` / `migrate` are placeholders for later months.
- `policy: drain` is the default. `manifests.py` reads it: `drain` adds a preStop hook (a script Kubernetes runs before stopping a container) that waits until the server reports no running or queued requests; `abort` adds nothing; anything else raises `NotImplementedError`.
- `params:` with `drain_timeout_s: 600`: `manifests.py` uses this as the pod's `terminationGracePeriodSeconds`. After 600 s, Kubernetes kills the pod even if requests are still running, so a stuck drain cannot hold a replica forever.

### Design notes

- **One home for defaults.** Every default value lives here and only here. The pydantic schema in `config.py` holds types and constraints but no values, so the two cannot drift apart (for example, schema says 4 threads, YAML says 8, and nobody notices which one won).
- **Everything that changes results is a config value.** Image tag, model file, threads, slots, KV size, scrape interval, chart version, CPU pinning, emulated startup delay, profiler step lengths: all here, so the resolved config fully describes a run. CLAUDE.md asks for pinned images and models for the same reason; NOTES.md Stage 1 records the image digest and model checksum.
- **Backend knobs are an untyped bag at this level** (`backend.params`) and get typed by the backend itself. Moving to vLLM in Phase 2 then means a new params schema in a new backend module, not changes to the main schema.
- **Same shape for all policies** (`policy` + `params`) means one schema class covers four sections and new policies need no schema change.
- **Pitfall: reserved fields look live.** Fields marked for later stages and several others (`min_replicas`, `max_replicas`, `victim_selection`, `routing`) are validated but not yet read. Changing them today has no effect on what runs.
- **Changing the SLO never needs re-measuring.** The capacity profile stores latency percentiles, not just verdicts, so a new `slo:` setting is applied to old measurements by recomputing (`judge_capacity` in `capacity.py`).
- **Cross-field check.** Besides the per-field checks (`min_replicas >= 0`, `max_replicas >= 1`), `ClusterCfg._replica_bounds` in `config.py` rejects any config where `min_replicas <= initial_replicas <= max_replicas` does not hold, so an inconsistent override fails at load time.
- **Pitfall: YAML typing.** Unquoted values are typed by YAML before pydantic sees them. Quote anything that must stay a string but could look like a number or bool (versions, `"on"`, `"no"`).

## `pyproject.toml`

**What this file is for.** `pyproject.toml` is the standard Python project file. It declares the package name and version, the Python version required, the libraries it depends on, the `pas` command, how to build the package, and pytest settings. `uv` (the package manager this repo uses) reads it to create `.venv` and install everything; `uv.lock` records the exact versions it resolved.

**Where it fits.** `uv sync` and `uv run ...` read it. The `[project.scripts]` entry is what makes `uv run pas ...` call `main()` in `src/pas/cli.py`. The dependencies are used by `src/pas/config.py` (pydantic, PyYAML), `src/pas/client.py`, `src/pas/cli.py`, `src/pas/prom.py` and `src/pas/deploy/cluster.py` (httpx). The pytest settings apply to everything in `tests/`.

TOML basics: `[section]` starts a table (like a dict), `[a.b]` is a nested table, `key = "value"` sets a value, and `[...]` on the right-hand side is a list. `#` starts a comment.

### Lines 1–11: [project]: name, version, Python, dependencies

```toml
[project]
name = "pas"
version = "0.1.0"
description = "Testbed for measuring GPU waste and SLO violations in elastic LLM serving"
requires-python = ">=3.12"
dependencies = [
    "pydantic>=2.7",   # typed, validated config (one schema for every experiment)
    "pyyaml>=6.0",     # config files are YAML
    "httpx>=0.27",     # async HTTP client with streaming (replayer, smoke test)
    "matplotlib>=3.11.2", # result plots (pas analyze)
]
```
- `[project]` is the standard table (defined by PEP 621) for package metadata.
- `name = "pas"` is the distribution name; it matches the import package `pas` under `src/`.
- `version = "0.1.0"` and `description = ...` are metadata. The description states the research goal.
- `requires-python = ">=3.12"` refuses to install on older Pythons. The code uses recent-Python features such as `X | None` type unions (3.10+) and `enum.StrEnum` (3.11+, in `backends/base.py`); 3.12 is the version installed and tested (NOTES.md, Environment).
- `dependencies = [...]` lists the runtime libraries, each with a minimum version (`>=`). The exact versions actually installed are pinned in `uv.lock`, which is committed, so everyone gets the same versions.
- `pydantic>=2.7`: data validation from type hints; `config.py` uses it for the schema. Its comment: one typed, validated config for every experiment.
- `pyyaml>=6.0`: YAML parser (imported as `yaml`).
- `httpx>=0.27`: HTTP client that supports both normal and `async` code and streaming responses. Streaming matters because TTFT is measured from when the first token arrives, not when the whole response ends.
- `matplotlib>=3.11.2`: the standard Python plotting library. `pas analyze` (`src/pas/analysis.py`) uses it to draw result charts as PNG files. It is imported only inside the plotting function, so every other command starts without paying matplotlib's import time.
- `]` closes the list.

### Lines 13–17: [project.scripts] and dev dependencies

```toml
[project.scripts]
pas = "pas.cli:main"

[dependency-groups]
dev = ["pytest>=8", "pytest-asyncio>=0.23"]
```
- `[project.scripts]` defines command-line programs that get installed into `.venv/bin/`.
- `pas = "pas.cli:main"` means: create a command `pas` that imports module `pas.cli` and calls its `main()` function, using its return value as the exit code. That is why `main()` in `cli.py` returns `0` or `1`.
- `[dependency-groups]` (PEP 735) lists dependencies needed only for development, not to run the package. `uv sync` installs the `dev` group by default.
- `dev = ["pytest>=8", "pytest-asyncio>=0.23"]`: pytest is the test runner; pytest-asyncio lets tests be `async def` functions (needed to test the async HTTP client).

### Lines 19–24: build system: how the package is built

```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/pas"]
```
- `[build-system]` tells packaging tools how to turn the source into an installable package (a "wheel").
- `requires = ["hatchling"]`: the build tool to download; `build-backend = "hatchling.build"`: the Python entry point of that tool. uv uses this to install `pas` itself into `.venv` in editable mode, so code changes take effect without reinstalling.
- `[tool.hatch.build.targets.wheel]` holds hatchling-specific settings for building a wheel.
- `packages = ["src/pas"]` says the package code is in `src/pas`. This is the "src layout": keeping code under `src/` means tests import the installed package, not a stray copy from the current directory.

### Lines 26–28: pytest settings

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
```
- `[tool.pytest.ini_options]` is where pytest reads its settings from `pyproject.toml`.
- `testpaths = ["tests"]` makes a bare `uv run pytest` look only in `tests/`, not in `.venv` or `data/`.
- `asyncio_mode = "auto"` tells pytest-asyncio to treat every `async def test_...` as an asyncio test automatically, so tests do not need an `@pytest.mark.asyncio` decorator each.

### Design notes

- **Few dependencies on purpose.** Three runtime libraries. Kubernetes, Docker, kind and Helm are driven through their command-line tools via `util.run()` instead of Python client libraries, so every action `pas` takes is printed as a command you can copy and run yourself.
- **Minimum versions here, exact versions in `uv.lock`.** `pyproject.toml` says what is compatible; the lockfile says what was actually used. Both are committed, which supports the reproducibility rule in CLAUDE.md.
- **Pitfall:** the `pas` command only exists inside the uv environment. Run it as `uv run pas ...` (CLAUDE.md), or activate `.venv` first.

## `src/pas/config.py`

**What this file is for.** It turns `configs/base.yaml` plus any overrides into one validated, typed `Config` object. It defines the schema (which keys exist, their types and constraints), the merge logic for override files and `--set` values, and a function to print the resolved config back as YAML.

**Where it fits.** It imports `PasError` from `src/pas/util.py`, and, inside `load_config()`, `get_backend` from `src/pas/backends/__init__.py`. `load_config()` is called once per command in `main()` in `src/pas/cli.py` (with the `-c` files and `--set` values), at the top of `scripts/stage2/load_spread.py` and `scripts/stage2/scaledown_inflight.py`, and throughout the tests (`tests/test_stage1.py`, `tests/test_stage2_manifests.py`, `tests/test_util_and_backend.py`, `tests/test_drain_script.py`). The `Config` type is used by every module that takes a `cfg` argument (backends, deploy, prom, cli). `REPO_ROOT` is also imported by `src/pas/deploy/manifests.py`. `dump_config()` is used by `pas config`. Validation errors raised here (`pydantic.ValidationError`, `PasError`) are caught in `cli.main()` and printed without a traceback.

A quick note on pydantic, which this file is built on: you declare a class whose attributes have type hints, and pydantic generates the code that checks incoming data against them. `Model.model_validate(some_dict)` returns an instance if the data fits, or raises `pydantic.ValidationError` listing every problem with its dotted path (e.g. `slo.ttft_m`). By default pydantic is "lax": it converts compatible values, so the int `4` becomes `4.0` for a `float` field and even the string `"500"` becomes `500.0` (checked with `uv run python -c ...`).

### Lines 1–15: module docstring: the four steps

```python
"""One config system for everything.

How it works:
  1. Load configs/base.yaml.
  2. Deep-merge each override file on top, in order (later files win).
  3. Apply `--set a.b.c=value` overrides from the command line.
  4. Validate the result against the pydantic schema below.

Validation catches typos early: an unknown key such as `slo.ttft_m` is an
error, not a silently ignored setting. A silently ignored setting is the
classic way to run an expensive experiment with the wrong parameters.

The resolved config (after all merging) is what gets saved with each result,
so a run can be reproduced from that single file.
"""
```
- The triple-quoted string at the top of a module is its docstring (shown by `help()` and editors). This one is the design summary of the file.
- Lines 3–7 list the four steps that `load_config()` performs, in order: load base, deep-merge override files (later wins), apply `--set` values, validate.
- Lines 9–11 explain why validation is strict: a typo like `slo.ttft_m` should be an error, because a silently ignored key means an expensive experiment runs with the default instead of what you asked for.
- Lines 13–14 state the reproducibility goal: the merged config is what gets saved with each result (via `dump_config()`; `RunDir` in `src/pas/results.py` writes it as `config.yaml`).

### Lines 17–26: imports

```python
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pas.util import PasError
```
- `from __future__ import annotations` makes Python store every type hint as a string instead of evaluating it when the function or class is defined. It allows hints to mention names defined later and avoids small runtime costs. Pydantic resolves these strings itself when building the model, so it works with pydantic classes too. The repo uses it at the top of every module for consistency.
- `import copy` gives `copy.deepcopy`, used in `deep_merge` to copy nested dicts so the inputs are never modified.
- `from pathlib import Path`: `Path` is an object for file paths; `/` joins path parts (`REPO_ROOT / "configs"`), and it has methods like `.read_text()` and `.exists()`.
- `from typing import Any, Literal`: `Any` is the "any type" hint, used for free-form values such as `params` dicts. `Literal["a", "b"]` is a type that allows only those exact values; pydantic rejects anything else with an error listing the allowed ones (used for `slo.mode`).
- `import yaml` is PyYAML; this file uses `safe_load` and `safe_dump`. "safe" means it only builds plain types (dict, list, str, int, float, bool, None), never arbitrary Python objects, so a YAML file cannot run code.
- `from pydantic import BaseModel, ConfigDict, Field, model_validator`: the base class for schemas, the settings object for a model, the helper for per-field constraints, and a decorator for checks that involve several fields at once (used for the replica bounds).
- `from pas.util import PasError`: the user-facing error type, used in `require_local_path`.

### Lines 28–29: repository paths

```python
REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CONFIG = REPO_ROOT / "configs" / "base.yaml"
```
- `REPO_ROOT = Path(__file__).resolve().parents[2]`: `__file__` is this file's path; `.resolve()` makes it absolute and follows symlinks; `.parents[0]` is `src/pas`, `[1]` is `src`, `[2]` is the repo root. Computing it from the file's own location means paths work no matter which directory you run `pas` from.
- `BASE_CONFIG` is the full path of `configs/base.yaml`. Uppercase names are a Python convention for module-level constants.

### Lines 32–34: _Strict: a base class that rejects unknown keys

```python
class _Strict(BaseModel):
    # extra="forbid" -> unknown keys are errors (see module docstring).
    model_config = ConfigDict(extra="forbid")
```
- `class _Strict(BaseModel):` defines a pydantic model with no fields of its own, used only as a parent class. The leading underscore marks it as private to this module by convention.
- The comment points back to the docstring's reasoning.
- `model_config = ConfigDict(extra="forbid")` is pydantic's way of setting model options. `extra="forbid"` means any key in the input that is not a declared field raises a validation error (the pydantic default is `"ignore"`, which would silently drop it). Every config class below inherits from `_Strict`, so this one line makes the whole tree strict. Verified: `load_config(sets=["slo.ttft_m=1"])` fails with `slo.ttft_m  Extra inputs are not permitted`.

### Lines 37–45: the "no defaults in the schema" rule, and ExperimentCfg

```python
# The schema below declares types and constraints only. Default VALUES live in
# exactly one place, configs/base.yaml, which is always loaded first. Defaults
# repeated here could silently disagree with the YAML.

class ExperimentCfg(_Strict):
    name: str
    seed: int
    results_dir: str
    require_ac_power: bool
```
- Lines 37–39 state the DRY rule for this file (DRY = "don't repeat yourself"): the schema has types and constraints only; values live only in `base.yaml`. Because `base.yaml` is always loaded first, every field is always present, so the schema can make every field required.
- `class ExperimentCfg(_Strict):` is the schema for the `experiment:` section.
- `name: str`, `seed: int`, `results_dir: str`: in a pydantic model, a class attribute with a type hint and no `=` value declares a *required* field of that type. If a key is missing or has the wrong type, validation fails.
- `require_ac_power: bool` (Stage 3) is the battery guard from `base.yaml`. Pydantic accepts YAML's `true`/`false`, and also strings such as `"false"` from `--set experiment.require_ac_power=false`, though `parse_set` already turns that into a real bool.

### Lines 48–52: ModelCfg fields

```python
class ModelCfg(_Strict):
    name: str
    hf_repo: str
    file: str
    local_dir: str
```
- `class ModelCfg(_Strict):` is the schema for the `model:` section, with four required string fields matching `base.yaml` lines 17–21.
- `local_dir` is kept as a `str` (not `Path`) so the dumped YAML shows it exactly as written; it is turned into a path by the property below.

### Lines 54–62: ModelCfg: where the weights file is

```python
    @property
    def local_path(self) -> Path:
        return REPO_ROOT / self.local_dir / self.file

    def require_local_path(self) -> Path:
        """The weights file, or a PasError telling the user how to get it."""
        if not self.local_path.exists():
            raise PasError(f"model file missing: {self.local_path}\nrun: uv run pas fetch-model")
        return self.local_path
```
- `@property` turns a method into a computed attribute: you write `cfg.model.local_path` (no parentheses) and Python calls the method. Properties are not fields, so they are not validated and not included in `model_dump()`.
- `def local_path(self) -> Path:` the `-> Path` annotation says it returns a `Path`.
- `return REPO_ROOT / self.local_dir / self.file` builds the absolute path of the weights file, e.g. `<repo>/data/models/qwen2.5-0.5b-instruct-q4_k_m.gguf`. It is anchored at `REPO_ROOT`, so it does not depend on your current directory. `pas fetch-model` uses it to decide whether to download.
- `def require_local_path(self) -> Path:` is a normal method (called with parentheses) used by commands that cannot work without the weights: `pas serve` and `pas cluster up`.
- Its docstring says it returns the path or raises a `PasError` with instructions.
- `if not self.local_path.exists():` checks the file system.
- `raise PasError(f"...")`: an f-string (`f"..."`) inserts the value of each `{expression}` into the text. The message names the missing path, then `\n` (a newline), then the exact command to fix it. Because it is a `PasError`, `cli.main()` prints it as `error: ...` and exits with status 1 instead of showing a traceback.
- `return self.local_path` hands back the path when it exists.

### Lines 65–72: BackendCfg: server kind, image, port, free-form params

```python
class BackendCfg(_Strict):
    kind: str
    local_host_port: int
    image: str
    port: int
    # Backend-specific knobs. Each backend validates them with its own schema
    # (see ModelServerBackend.Params), because they differ per server.
    params: dict[str, Any]
```
- `class BackendCfg(_Strict):` is the schema for `backend:`.
- `kind: str`, `image: str`, `port: int` are required fields.
- `local_host_port: int` (Stage 3) is the laptop-side port of the `pas serve` container; `server_url()` below reads it for `--target local`.
- Lines 70–71 explain why `params` is not typed in detail here: the knobs differ per server, so each backend has its own params schema (`ModelServerBackend.Params`; for llama.cpp that is `LlamaCppParams` with `threads`, `parallel`, `ctx_size`, `cache_prompt`).
- `params: dict[str, Any]` accepts any mapping with string keys. Strictness is not lost: `load_config()` (lines 212–217) validates it against the backend's own schema, which also forbids extra keys.

### Lines 75–79: HardwareCfg: per-replica resources

```python
class HardwareCfg(_Strict):
    profile: str
    cpus_per_replica: float = Field(gt=0)
    memory_per_replica: str
    cpuset: str | None
```
- `class HardwareCfg(_Strict):` is the schema for `hardware:`.
- `profile: str` and `memory_per_replica: str` are plain strings (`"1Gi"` is passed to Kubernetes unchanged).
- `cpus_per_replica: float = Field(gt=0)`: here the `=` is not a default value. `Field(...)` attaches constraints to the field, and since it has no `default=`, the field stays required. `gt=0` means "greater than 0". It is a `float` because Kubernetes accepts fractional CPUs such as `0.5`; `manifests.py` and `cli.py` format it with `:g`, which prints `4.0` as `4`.
- `cpuset: str | None` (Stage 3) is a string such as `"0-3"`, or `None` for "no pinning". It is not checked further here; Docker rejects a malformed cpuset when `pas serve` starts the container.

### Lines 82–96: ClusterCfg fields and constraints

```python
class ClusterCfg(_Strict):
    provider: str
    name: str
    namespace: str
    initial_replicas: int = Field(ge=0)
    min_replicas: int = Field(ge=0)
    max_replicas: int = Field(ge=1)
    node_image: str | None
    # Whole seconds: Prometheus durations like "0.5s" are invalid.
    scrape_interval_s: int = Field(ge=1)
    llm_host_port: int
    prometheus_host_port: int
    grafana_host_port: int
    monitoring_chart_version: str
    emulated_startup_delay_s: float = Field(ge=0)
```
- `class ClusterCfg(_Strict):` is the schema for `cluster:`.
- `provider`, `name`, `namespace` are required strings.
- `initial_replicas: int = Field(ge=0)` and `min_replicas: int = Field(ge=0)`: `ge` means "greater than or equal to", so 0 is allowed (a cluster scaled to zero). `max_replicas: int = Field(ge=1)` requires at least 1. Verified: `--set cluster.max_replicas=0` fails with "Input should be greater than or equal to 1".
- `node_image: str | None`: the `|` makes a union type, "a string or None". It is still required (the key must be present), but `null` is an accepted value.
- The comment on line 90 explains the next constraint: Prometheus durations must be whole units, and `"0.5s"` is rejected by Prometheus. This was a finding of the Stage 2 code review (NOTES.md, item 4).
- `scrape_interval_s: int = Field(ge=1)` enforces a whole number of seconds, at least 1.
- The three `*_host_port: int` fields are the laptop-side ports, and `monitoring_chart_version: str` is the pinned Helm chart version.
- `emulated_startup_delay_s: float = Field(ge=0)` (Stage 3) is the emulated startup delay in seconds. `ge=0` rejects a negative sleep; 0 turns the emulation off, and the type is `float` so a fraction like `0.5` is accepted; `manifests.py` writes the value into a `sleep` command in an init container.

### Lines 98–104: ClusterCfg._replica_bounds: a check across several fields

```python
    @model_validator(mode="after")
    def _replica_bounds(self) -> ClusterCfg:
        """min <= initial <= max, checked after all fields are parsed."""
        if not self.min_replicas <= self.initial_replicas <= self.max_replicas:
            raise ValueError(f"need min_replicas <= initial_replicas <= max_replicas, got "
                             f"{self.min_replicas} / {self.initial_replicas} / {self.max_replicas}")
        return self
```
- `@model_validator(mode="after")`: a pydantic decorator for a check that needs *several* fields at once. `Field(ge=...)` can only look at one field. `mode="after"` means it runs after every field has been parsed and type-checked, so `self` is a complete `ClusterCfg`.
- `def _replica_bounds(self) -> ClusterCfg:`: the leading underscore marks it as internal; nobody calls it by hand, pydantic does during validation.
- The docstring states the rule: `min_replicas <= initial_replicas <= max_replicas`.
- `if not self.min_replicas <= self.initial_replicas <= self.max_replicas:` uses Python's chained comparison: `a <= b <= c` means `a <= b and b <= c`.
- `raise ValueError(...)`: inside a validator, pydantic turns a `ValueError` into a normal validation error, so the CLI reports it as "invalid config" with the message. Example: `--set cluster.initial_replicas=9` fails with "need min_replicas <= initial_replicas <= max_replicas, got 1 / 9 / 4". This was found while writing this walkthrough: before, nothing stopped `initial_replicas` from exceeding `max_replicas`.
- `return self`: an "after" validator must return the (possibly modified) model.

### Lines 106–109: ClusterCfg.context: the kubectl context name

```python
    @property
    def context(self) -> str:
        """kubectl context name. Always passed explicitly, so pas never touches another cluster."""
        return f"kind-{self.name}"
```
- `@property` again: `cfg.cluster.context` is computed, not stored.
- The docstring explains the safety rule: the context name is passed explicitly to every `kubectl` call (see `kubectl()` in `deploy/cluster.py`, which builds `["kubectl", "--context", cfg.cluster.context, ...]`) and to `helm --kube-context`. A kubectl "context" selects which cluster a command talks to. If `pas` relied on your current default context, it could act on some other cluster you happen to have selected.
- `return f"kind-{self.name}"` follows kind's naming rule: cluster `pas` gets context `kind-pas`.

### Lines 112–125: TraceCfg

```python
class TraceCfg(_Strict):
    name: str
    url: str
    path: str
    window_start_s: float = Field(ge=0)
    window_duration_s: float = Field(gt=0)
    time_compression: float = Field(gt=0)
    rate_scale: float = Field(gt=0)
    duplicate_jitter_s: float = Field(ge=0)
    skip_failed: bool
    spread_within_second: bool
    models: list[str]
    max_input_tokens: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)
```
- `class TraceCfg(_Strict):` is the schema for `trace:` (read by `src/pas/trace.py` in Stage 4). All fields are required; the values live in `base.yaml`.
- `name`, `url` and `path` are plain strings: which trace, where to download it, where it is stored.
- `Field(ge=0)` / `Field(gt=0)` are constraints, not defaults: `ge` = "greater than or equal", `gt` = "strictly greater than". The window may start at second 0 but must have a positive length; `time_compression` and `rate_scale` must be positive because the code divides by the first and a scale of 0 would replay nothing; the jitter may be 0 (copies at the same instant). A wrong value fails when the config is loaded, not halfway through a 20-minute replay.
- `skip_failed: bool` and `spread_within_second: bool` accept YAML `true`/`false`; `models: list[str]` must be a list of strings (an empty list means "all models").
- `max_input_tokens` and `max_output_tokens` must be at least 1: a request needs a prompt, and a 0-token answer measures nothing.

### Lines 128–132: SloCfg

```python
class SloCfg(_Strict):
    mode: Literal["scaled", "fixed"]
    ttft_scale: float = Field(gt=0)
    ttft_ms: float = Field(gt=0)
    tpot_ms: float = Field(gt=0)
```
- `class SloCfg(_Strict):` is the schema for `slo:`.
- `mode: Literal["scaled", "fixed"]`: only these two words are accepted, so a typo like `scaling` fails at load time instead of silently picking one of the modes.
- `ttft_scale` (the multiplier of the idle TTFT in scaled mode), `ttft_ms` (the fixed-mode TTFT limit) and `tpot_ms` (the TPOT limit in both modes) must all be positive. All four are required even though each mode uses only some of them, so switching mode with `--set slo.mode=fixed` never finds a missing value. `src/pas/slo.py` turns them into per-request limits.

### Lines 135–138: StartupProfilingCfg: settings of the startup profiler

```python
class StartupProfilingCfg(_Strict):
    runs: int = Field(ge=1)
    drop_page_cache: bool
    probe_output_tokens: int = Field(ge=2)   # >= 2 so TPOT is defined
```
- `class StartupProfilingCfg(_Strict):` is the schema for `profiling.startup:` (Stage 3).
- `runs: int = Field(ge=1)`: at least one replica start per condition.
- `drop_page_cache: bool`: whether to empty Linux's file cache before each start (see `base.yaml`).
- `probe_output_tokens: int = Field(ge=2)`: the comment explains the lower bound. TPOT is the time *between* output tokens, so a request with one output token has no TPOT at all; requiring at least 2 turns a would-be confusing empty result into a load-time error.

### Lines 141–148: CapacityProfilingCfg: settings of the capacity profiler

```python
class CapacityProfilingCfg(_Strict):
    mixes: list[tuple[int, int]] = Field(min_length=1)   # (input tokens, output tokens)
    concurrency: list[int] = Field(min_length=1)
    rate_fractions: list[float] = Field(min_length=1)
    min_requests_per_step: int = Field(ge=1)
    min_step_s: float = Field(gt=0)
    max_step_s: float = Field(gt=0)
    settle_s: float = Field(ge=0)
```
- `class CapacityProfilingCfg(_Strict):` is the schema for `profiling.capacity:` (Stage 3).
- `mixes: list[tuple[int, int]] = Field(min_length=1)`: a list of pairs. `tuple[int, int]` means exactly two ints, so YAML's `[128, 128]` is accepted and converted to the tuple `(128, 128)`, while `[128]` or `[128, 128, 1]` is rejected. `min_length=1` on a list means "not empty": an empty sweep would measure nothing. The comment says what the two numbers are.
- `concurrency: list[int]` and `rate_fractions: list[float]`, also non-empty: the closed-loop client counts and the open-loop arrival-rate fractions.
- `min_requests_per_step: int = Field(ge=1)`: the number of requests a step should collect before its percentiles are trusted.
- `min_step_s` and `max_step_s` (`gt=0`, strictly positive) bound a step's length in seconds; `settle_s` (`ge=0`) may be 0 to skip the pause between steps. Nothing here checks that `min_step_s <= max_step_s`; with the opposite order, the profiler's `min(max(...), max_step_s)` simply uses `max_step_s`.

### Lines 151–154: ProfilingCfg: the `profiling:` section

```python
class ProfilingCfg(_Strict):
    profiles_dir: str
    startup: StartupProfilingCfg
    capacity: CapacityProfilingCfg
```
- `class ProfilingCfg(_Strict):` is the schema for the whole `profiling:` section. It nests the two classes above, just as `Config` nests the section classes, so `cfg.profiling.capacity.mixes` is fully typed.
- `profiles_dir: str` is the folder for the committed profile summaries.

### Lines 157–161: PluginCfg: one schema for every pluggable choice

```python
class PluginCfg(_Strict):
    """Selects one implementation of a pluggable interface, plus its knobs."""

    policy: str
    params: dict[str, Any]
```
- `class PluginCfg(_Strict):` is shared by the four policy sections (`autoscaler`, `victim_selection`, `routing`, `request_action`).
- The docstring says what it is: which implementation to use, plus its settings.
- `policy: str` names the implementation; `params: dict[str, Any]` is a free-form bag of knobs. Unlike `backend.params`, these are not checked by `load_config()`. The one that is used today, `request_action.params` with `policy: drain`, is validated later by `DrainParams` in `manifests.py` (unknown keys forbidden) when the Kubernetes objects are generated (`pas cluster up` / `pas cluster render`), so a typo such as `drain_timeot_s` fails there, not in `pas config` (see Design notes). The other three sections' params are not validated at all yet.

### Lines 164–176: Config: the root of the tree

```python
class Config(_Strict):
    experiment: ExperimentCfg
    model: ModelCfg
    backend: BackendCfg
    hardware: HardwareCfg
    cluster: ClusterCfg
    trace: TraceCfg
    slo: SloCfg
    profiling: ProfilingCfg
    autoscaler: PluginCfg
    victim_selection: PluginCfg
    routing: PluginCfg
    request_action: PluginCfg
```
- `class Config(_Strict):` is the top-level schema. Each field's type is one of the section classes above, so pydantic validates the whole nested structure in one call, and the result is nested objects you access with dots: `cfg.backend.params`, `cfg.cluster.context`.
- Field names match the top-level keys in `base.yaml` exactly. Because `Config` is also `_Strict`, a misspelled top-level section (`slos:`) is an error too.
- The same `PluginCfg` type is reused for the last four fields.
- Field order here is also the order in which `dump_config()` prints sections, and it matches `base.yaml` (`profiling` sits between `slo` and `autoscaler` in both).

### Lines 179–186: server_url: which server a command talks to

```python
def server_url(cfg: Config, target: str) -> str:
    """Base URL of the model server to talk to.

    target "local"   = the single `pas serve` Docker container
    target "cluster" = the Kubernetes Service, which spreads requests over all replicas
    """
    port = {"local": cfg.backend.local_host_port, "cluster": cfg.cluster.llm_host_port}[target]
    return f"http://localhost:{port}"
```
- `def server_url(cfg: Config, target: str) -> str:` (Stage 3) maps a *target* name to the URL of a model server. There are two places a server can run in this testbed, and both are reached through a port on `localhost`.
- The docstring names them. `"local"` is the one Docker container started by `pas serve` (Stage 1). `"cluster"` is the Kubernetes Service in kind (Stage 2), which forwards each connection to one of the replicas.
- `port = {...}[target]` builds a small dict from target name to port and looks the target up in it. An unknown target raises `KeyError`; in practice `argparse` in `cli.py` only allows the two valid names (`choices=["local", "cluster"]`), so that cannot happen from the command line.
- `return f"http://localhost:{port}"` returns the base URL, e.g. `http://localhost:18080`; callers append paths like `/health`.
- Why a function in `config.py`: `pas smoke`, `pas serve`, `pas profile capacity` and the startup profiler all need this URL. Before Stage 3, `cli.py` had a private `_base_url()` helper and a `--host-port` option where you typed the port number yourself; naming the target instead (`--target cluster`) and keeping the ports in the config means there is one source of truth for each port.

### Lines 189–197: deep_merge: layering one dict onto another

```python
def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into a copy of `base`. Dicts merge; anything else replaces."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out
```
- `def deep_merge(base: dict, override: dict) -> dict:` takes two nested dicts and returns a new one.
- The docstring states the rule: nested dicts are merged key by key; any other value (number, string, list, None) replaces the old one.
- `out = copy.deepcopy(base)` copies `base` including all nested dicts, so changing `out` can never change the caller's data (`tests/test_stage1.py::test_deep_merge_does_not_mutate_inputs` checks this).
- `for k, v in override.items():` loops over each key/value pair of the override.
- `if isinstance(v, dict) and isinstance(out.get(k), dict):` both sides are dicts → merge them. `out.get(k)` returns `None` when the key is missing, which is not a dict, so new keys take the `else` branch.
- `out[k] = deep_merge(out[k], v)` is recursion: the function calls itself one level deeper, so overriding `backend.params.threads` keeps `parallel`, `ctx_size` and `cache_prompt`.
- `out[k] = copy.deepcopy(v)` replaces the value (copied, so later merges cannot modify the override's own data). Lists are replaced whole, not appended to: merging `{"l": [3]}` onto `{"l": [1, 2]}` gives `[3]`.
- `return out` returns the merged copy.

### Lines 200–208: parse_set: turning --set into a nested dict

```python
def parse_set(expr: str) -> dict:
    """Turn 'a.b.c=3' into {'a': {'b': {'c': 3}}}. The value is parsed as YAML, so 3 -> int, true -> bool."""
    if "=" not in expr:
        raise PasError(f"--set expects key.path=value, got {expr!r}")
    path, raw = expr.split("=", 1)
    value: Any = yaml.safe_load(raw)
    for key in reversed(path.strip().split(".")):
        value = {key: value}
    return value
```
- `def parse_set(expr: str) -> dict:` converts one `--set` argument.
- The docstring gives the example `'a.b.c=3'` → `{'a': {'b': {'c': 3}}}`, and says the right side is parsed as YAML, so types come out right (`3` → int, `true` → bool, `null` → None, `1Gi` → string).
- `if "=" not in expr: raise PasError(...)`: a malformed `--set` is a user mistake, so it raises `PasError`, which `cli.main` prints as a one-line `error: ...` with exit status 1 instead of a Python traceback (fixed while writing this walkthrough; it used to be a `ValueError` and showed a traceback). `{expr!r}` inside the f-string inserts `repr(expr)`, i.e. the value with quotes, so the message shows exactly what was typed.
- `path, raw = expr.split("=", 1)` splits at the *first* `=` only (the `1` is the maximum number of splits), so a value may itself contain `=`: `x=a=b` gives key `x`, value `"a=b"`. The two-element result is unpacked into two variables.
- `value: Any = yaml.safe_load(raw)` parses the text after `=` as a YAML value. The `: Any` annotation tells type checkers the variable will hold different types over the loop.
- `for key in reversed(path.strip().split(".")):` splits `a.b.c` into `["a", "b", "c"]` and walks it backwards: `c`, then `b`, then `a`. `.strip()` removes spaces around the whole path.
- `value = {key: value}` wraps the value one level each time: `3` → `{"c": 3}` → `{"b": {"c": 3}}` → `{"a": {"b": {"c": 3}}}`.
- `return value` returns the nested dict, ready for `deep_merge`.

### Lines 211–218: load_config: base, files, sets, validate

```python
def load_config(files: list[str | Path] = (), sets: list[str] = ()) -> Config:
    """base.yaml, then each override file in order, then each --set; validated."""
    data = yaml.safe_load(BASE_CONFIG.read_text())
    for f in files:
        data = deep_merge(data, yaml.safe_load(Path(f).read_text()) or {})
    for s in sets:
        data = deep_merge(data, parse_set(s))
    cfg = Config.model_validate(data)
```
- `def load_config(files: list[str | Path] = (), sets: list[str] = ()) -> Config:` both arguments are optional. The defaults are empty tuples `()` rather than `[]` on purpose: a default value is created once and shared by all calls, so a mutable default list could be changed by one call and leak into the next. A tuple cannot be changed. The hint says `list`, but anything iterable works because the function only loops over it. `cli.py` calls it as `load_config(args.config, args.set)`.
- The docstring summarizes the order of layers.
- `data = yaml.safe_load(BASE_CONFIG.read_text())` reads `base.yaml` into a nested dict.
- `for f in files:` applies each override file in the given order, so later files win.
- `yaml.safe_load(Path(f).read_text()) or {}`: an empty YAML file loads as `None`; `or {}` turns that into an empty dict so an empty override file is harmless. The result is deep-merged onto `data`.
- `for s in sets:` then applies each `--set`, after all files, so the command line wins over files.
- `cfg = Config.model_validate(data)` validates the merged dict against the schema and builds the typed `Config` object. On any problem it raises `pydantic.ValidationError` listing all errors at once.

### Lines 219–224: load_config: validate backend params early

```python
    # Also validate backend.params against the chosen backend's schema, so a
    # typo there fails now, not halfway through an experiment. (Imported here
    # because the backends module itself imports this one.)
    from pas.backends import get_backend
    get_backend(cfg)
    return cfg
```
- The comment explains two things. First, why: `backend.params` is a free-form dict in the main schema, so a typo there would only be caught when the backend is first used, perhaps halfway through an experiment. Second, why the import is inside the function: `pas.backends` imports `pas.config` (it needs `Config`), so importing `pas.backends` at the top of this file would create a circular import (each module waiting for the other to finish loading). Importing inside the function delays it until `load_config()` runs, when both modules are fully loaded.
- `from pas.backends import get_backend` performs that delayed import.
- `get_backend(cfg)` creates the backend object and throws it away; it is called only for its checks. It raises `PasError` for an unknown `backend.kind`, and the backend's constructor (`ModelServerBackend.__init__` in `backends/base.py`) runs `self.Params.model_validate(cfg.backend.params)`, which raises `pydantic.ValidationError` for an unknown or mistyped knob (tested by `test_backend_params_typo_is_rejected_at_load`).
- `return cfg` returns the fully validated config.

### Lines 227–229: dump_config: the resolved config as YAML

```python
def dump_config(cfg: Config) -> str:
    """The resolved config as YAML: what gets saved next to every result."""
    return yaml.safe_dump(cfg.model_dump(mode="json"), sort_keys=False)
```
- `def dump_config(cfg: Config) -> str:` converts the config back to YAML text.
- The docstring says this is what gets saved next to every result. Its callers are `pas config` (`cmd_config` in `cli.py`), which prints it, and `RunDir` in `src/pas/results.py`, which saves it as `config.yaml` in every results folder.
- `cfg.model_dump(mode="json")` converts the model tree to plain dicts. `mode="json"` makes every value JSON-compatible (for example, a `Path` would become a string), which keeps `safe_dump` from failing on Python-only types. Properties such as `local_path` and `context` are not fields, so they are not included.
- `yaml.safe_dump(..., sort_keys=False)` writes YAML. By default PyYAML sorts keys alphabetically; `sort_keys=False` keeps the schema's field order, so the output reads in the same order as `base.yaml`.

### Design notes

- **Defaults in one place.** Values live only in `base.yaml`; the schema has types and constraints only, and every field is required. If you add a key to the schema but forget `base.yaml`, every command fails at load time with "Field required", which is loud and immediate rather than a silent disagreement.
- **Strict everywhere.** `_Strict` (`extra="forbid"`) covers the main tree, and `BackendParams` in `backends/base.py` repeats the same setting for backend knobs, so a typo anywhere in `backend.*` fails at load time.
- **Validate at the boundary.** All checking happens once, in `load_config()`, before any command acts. Later code can trust `cfg` and does not re-check types.
- **Merge order is the precedence order:** base < override files (in order) < `--set` (in order).
- **Pitfall: overrides cannot delete keys.** Because dicts merge, setting `params: {}` in an override file leaves the base's params in place, and a misspelled key inside a `PluginCfg.params` dict is added next to the real one. For `request_action.params` under `drain` that typo is caught by `DrainParams` in `manifests.py`, but only when manifests are generated (`pas cluster up`/`render`), not at load time; the other policy sections' params are not validated at all yet. Only `backend.params` is checked inside `load_config()`.
- **Pitfall: lax type conversion.** Pydantic converts compatible values (`"500"` → `500.0` for a float). Usually helpful; just know that a quoted number in YAML will not be rejected.
- **A malformed `--set` is a clean user error.** `parse_set()` raises `PasError`, so `uv run pas config --set a.b` prints `error: --set expects key.path=value, got 'a.b'` and exits with status 1, no traceback (checked by `test_cli_reports_user_errors_without_traceback`).
- **Reproducibility: the resolved config travels with each result.** Since Stage 3, every results folder created by `RunDir` (`src/pas/results.py`) contains `config.yaml` from `dump_config()`, as CLAUDE.md requires. Commands that do not write results (`pas smoke`, `pas serve`) do not save it.

## `src/pas/util.py`

**What this file is for.** Four small tools used across the package: `PasError`, an exception for expected failures that should print a clean message; `run()`, a wrapper around `subprocess.run` that prints each external command before running it; `download()`, which saves a file from the web safely; and `wait_until()`, a polling loop with a timeout.

**Where it fits.** `PasError` is raised in `src/pas/config.py` (missing model file), `src/pas/backends/__init__.py` (unknown backend), `src/pas/cli.py` (server not ready, failed smoke checks) and `src/pas/deploy/cluster.py` (missing tools, cluster mismatch, image import failures); it is caught in one place, `main()` in `src/pas/cli.py`, which prints `error: <message>` to stderr and returns exit status 1 (`main()` also catches `pydantic.ValidationError` and `subprocess.CalledProcessError` the same way). `run()` is how `src/pas/cli.py` drives Docker and how `src/pas/deploy/cluster.py` drives `kind`, `kubectl`, `docker` and `helm`. `download()` is used by `pas fetch-model` and `pas fetch-trace` (both through `_fetch` in `cli.py`). `wait_until()` is used by `pas serve` in `cli.py` (wait for `/health` to return 200) and by `cluster.py` (wait until Prometheus scrapes every ready pod). `tests/test_util_and_backend.py` tests `wait_until()`.

### Lines 1–11: docstring and imports

```python
"""Small helpers shared across the package: user-facing errors, shell commands, polling."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx
```
- The module docstring lists the three kinds of helpers in the file.
- `from __future__ import annotations` stores type hints as strings (see the `config.py` section); here it simply keeps all modules consistent.
- `import subprocess`: the standard library module for running other programs (child processes).
- `import sys`: used for `sys.stdout.flush()`.
- `import time`: used for `time.monotonic()` and `time.sleep()`.
- `from collections.abc import Callable`: the type hint for "something you can call", used for `wait_until`'s `check` argument.
- `from pathlib import Path`: the file-path type, used by `download()`.
- `import httpx`: the HTTP client library the whole project uses (also for model requests in `client.py`); `download()` uses its streaming mode. It is a third-party package, so it comes after a blank line, below the standard-library imports.

### Lines 14–19: PasError: errors meant for the user

```python
class PasError(Exception):
    """An expected failure with a message meant for the user (missing model, wrong cluster, ...).

    `pas` prints the message and exits with status 1, without a Python traceback.
    Unexpected bugs still raise ordinary exceptions and show the full traceback.
    """
```
- `class PasError(Exception):` defines a new exception type by subclassing Python's built-in `Exception`. It adds no code; it exists so that `except PasError` can tell "expected problem with a clear message" apart from every other exception.
- The class body is only a docstring (a class needs at least one statement, and a docstring counts). It explains the contract: `pas` prints the message and exits with status 1 without a traceback (that happens in `cli.main()`), while unexpected bugs keep raising normal exceptions so you still see the full traceback when something is actually broken.

### Lines 22–30: run(): signature and docstring

```python
def run(cmd: list[str], *, input: str | None = None, check: bool = True,
        echo: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a command.

    echo     print the command first, so you can see (and copy) what pas does.
    capture  collect stdout/stderr as text (for commands whose output we parse)
             instead of letting them stream to the terminal.
    check    raise CalledProcessError if the command fails.
    """
```
- `def run(cmd: list[str], *, input: str | None = None, check: bool = True, echo: bool = True, capture: bool = False) -> subprocess.CompletedProcess:` (split over two lines).
- `cmd: list[str]` is the command as a list, e.g. `["kubectl", "--context", "kind-pas", "get", "pods"]`. Passing a list (not one string) means no shell is involved: each element reaches the program as exactly one argument, so spaces or special characters in values cannot be misinterpreted.
- The bare `*` makes every parameter after it keyword-only: callers must write `run(cmd, capture=True)`, never `run(cmd, None, True, ...)`. This keeps calls readable and prevents mixing up the booleans.
- `input: str | None = None` is text to send to the command's standard input (stdin). `cluster.py` uses it to pipe generated YAML into `kubectl apply -f -` (`-f -` means "read from stdin"). The name shadows Python's built-in `input()` function, but only inside this function.
- `check: bool = True` raise on failure (see below), `echo: bool = True` print the command first, `capture: bool = False` collect output instead of streaming it.
- `-> subprocess.CompletedProcess` is the return type: an object with `.returncode` (0 means success), `.stdout` and `.stderr`.
- The docstring explains the three flags. `capture` is for commands whose output the code parses (for example `kind get clusters`, or `docker inspect` whose JSON output is read). `check` raises `subprocess.CalledProcessError` when the command exits with a non-zero status; that exception carries the return code, the command and any captured output.

### Lines 31–36: run(): body

```python
    if echo:
        print("  $ " + " ".join(cmd))
    # Flush our own output first, or (when redirected to a file) it appears
    # after the subprocess's output, which writes straight to the file.
    sys.stdout.flush()
    return subprocess.run(cmd, input=input, text=True, check=check, capture_output=capture)
```
- `if echo: print("  $ " + " ".join(cmd))` prints the command with a `$ ` prompt, so the terminal shows exactly what `pas` runs and you can copy it to run by hand. Calls that only probe state or do routine housekeeping (e.g. `kind get clusters`, `docker inspect`, or `docker rm -f` of a leftover container) pass `echo=False` to keep the output short.
- The comment explains the flush. Python buffers `print` output: when stdout is a terminal it is flushed at each newline, but when stdout is redirected to a file it collects in memory and is written later. The child process writes straight to the same file, so without a flush its output could appear before our `$ command` line.
- `sys.stdout.flush()` forces Python's buffered output out now.
- `return subprocess.run(cmd, input=input, text=True, check=check, capture_output=capture)` runs the command and waits for it to finish. `text=True` means `input`, `stdout` and `stderr` are `str` instead of `bytes`. `capture_output=True` stores stdout and stderr on the result; when `False`, the command's output goes directly to your terminal. With `check=True`, a non-zero exit raises `CalledProcessError`.

### Lines 39–54: download(): save a URL to a file, safely

```python
def download(url: str, path: Path) -> None:
    """Download `url` to `path`, streaming 1 MiB at a time (never the whole file in RAM).

    It writes to `<path>.part` and renames at the end; rename is atomic, so a
    half-downloaded file can never be mistaken for a complete one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    print(f"downloading {url}")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for block in r.iter_bytes(1 << 20):
                f.write(block)
    tmp.rename(path)
    print(f"saved {path} ({path.stat().st_size / 1e6:.0f} MB)")
```
- `download()` used to be written inline in `pas fetch-model`; Stage 4 needed the same thing for the trace (`pas fetch-trace`), so it moved here (one implementation, not two copies).
- The docstring states the two safety properties. *Streaming*: the file is received and written in 1 MiB pieces, so a 400 MB model never has to fit in memory at once. *Atomic rename*: the data first goes to `<path>.part` and only gets its real name when complete. Renaming a file within one filesystem is atomic (it happens completely or not at all), so if the download is interrupted (Ctrl-C, network error), `path` does not exist and the next run downloads again; the code never finds a truncated file under the real name and treats it as complete.
- `path.parent.mkdir(parents=True, exist_ok=True)` creates the target folder (and any missing parent folders); `exist_ok=True` means no error if it already exists.
- `path.with_suffix(path.suffix + ".part")` builds the temporary name: `BurstGPT_1.csv` becomes `BurstGPT_1.csv.part` (the existing suffix `.csv` is replaced by `.csv.part`).
- `httpx.stream("GET", url, ...)` sends the request but does not read the body yet; the `with` block makes sure the connection is closed afterwards. `follow_redirects=True` is needed because both GitHub release and Hugging Face downloads answer with a redirect to the actual storage server. `timeout=60` gives up if the server is silent for 60 s.
- `r.raise_for_status()` raises an `httpx.HTTPStatusError` for a 4xx/5xx answer (for example 404 for a wrong URL), instead of saving the error page as if it were the file.
- `open(tmp, "wb")` opens the temporary file for writing bytes; `r.iter_bytes(1 << 20)` yields the body in pieces of 2^20 bytes = 1 MiB (`1 << 20` shifts the bit 1 left by 20 places); each piece is written as it arrives.
- `tmp.rename(path)` gives the finished file its real name, and the last line prints its size in MB (`st_size` is bytes; `:.0f` formats with no decimals).

### Lines 57–63: wait_until(): signature and docstring

```python
def wait_until(check: Callable[[], bool], timeout_s: float, interval_s: float,
               retry_on: tuple[type[BaseException], ...] = ()) -> bool:
    """Call `check()` every `interval_s` until it returns True (-> True) or `timeout_s` passes (-> False).

    Exceptions listed in `retry_on` count as "not yet", for example a server
    that isn't listening yet. Any other exception propagates.
    """
```
- `def wait_until(check: Callable[[], bool], timeout_s: float, interval_s: float, retry_on: tuple[type[BaseException], ...] = ()) -> bool:` (split over two lines).
- `check: Callable[[], bool]` is a function taking no arguments and returning a bool. Callers usually pass a `lambda` (an inline unnamed function), e.g. in `cli.py`: `lambda: httpx.get(health, timeout=1).status_code == 200`.
- `timeout_s` is the total time to keep trying, `interval_s` the pause between attempts.
- `retry_on: tuple[type[BaseException], ...] = ()` is a tuple of exception *classes* (`type[...]` means "the class itself, not an instance"; `...` means "any length"). The default empty tuple means no exception is treated as "not yet".
- `-> bool` returns `True` on success, `False` on timeout. It does not raise on timeout, so each caller decides what a timeout means; both callers turn `False` into a `PasError` with a specific message.
- The docstring states the contract, including that exceptions not in `retry_on` propagate (are raised to the caller). Example from `cli.py`: `retry_on=(httpx.HTTPError,)`, because a connection error while the server is still starting just means "not ready yet". `cluster.py` also retries `KeyError`, `ValueError` and `subprocess.CalledProcessError`, since Prometheus or the API server can be briefly unreachable during startup.

### Lines 64–74: wait_until(): the polling loop

```python
    # monotonic: a clock that never jumps backwards, unlike wall-clock time.
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if check():
                return True
        except retry_on:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval_s)
```
- The comment explains the clock choice. `time.monotonic()` returns seconds from an arbitrary starting point and never goes backwards, even if the system clock is changed (NTP sync, daylight saving, a manual change). Wall-clock time (`time.time()`) can jump, which could end a wait early or stretch it. Monotonic time is the right tool for deadlines. (`time.perf_counter()`, used in `cli.py` to time server startup, is also monotonic but with the highest available resolution; it is meant for measuring short durations. On this Linux machine `monotonic` already has nanosecond resolution, so either would work here.)
- `deadline = time.monotonic() + timeout_s` computes when to give up.
- `while True:` loops until one of the `return` statements runs.
- `try: if check(): return True` calls the check; if it returns something true, success. Note that `check()` always runs at least once, even with `timeout_s=0`.
- `except retry_on: pass`: an `except` clause can take a tuple of exception classes and catches any of them. `pass` means "do nothing", so a listed exception is treated like `check()` returning `False`. With the default empty tuple, `except ()` matches nothing and every exception propagates (verified with a small snippet; also tested by `test_wait_until_retries_listed_exceptions_only`).
- `if time.monotonic() >= deadline: return False` gives up once the deadline has passed. The deadline is checked *after* each attempt, so the last attempt can start just before the deadline.
- `time.sleep(interval_s)` pauses before the next attempt. This is a blocking sleep, so `wait_until` is for ordinary (synchronous) code, not inside `async` functions where it would freeze the event loop.

### Design notes

- **Expected vs unexpected errors.** `PasError` is the exception type for problems the user can fix; the CLI turns it (and also `pydantic.ValidationError` and `subprocess.CalledProcessError`) into a clean message. Everything else shows a traceback on purpose, so real bugs are not hidden. When adding a new failure mode that the user can fix (missing tool, wrong setting), raise `PasError` with the fix in the message, as `require_local_path()` does.
- **Visible commands.** `run()` echoes by default, so `pas cluster up` prints a readable log of every `kind`, `kubectl`, `docker` and `helm` call. This doubles as documentation for learning what the tool does.
- **One polling helper with explicit retry rules.** Both waits (server health, Prometheus scrape targets) share the same loop; only the condition and the list of "not yet" exceptions differ. Listing exceptions explicitly means a real bug inside `check()` (say, a `TypeError`) fails immediately instead of being retried silently until the timeout.
- **`CalledProcessError` is not a `PasError`, but the CLI handles both.** With the default `check=True`, a failing command raises `subprocess.CalledProcessError`. `cli.main()` catches it separately and prints `error: command failed (exit N): <command>` plus the last 2000 characters of the captured stderr (if output was not captured, the command's own error output already appeared above), then exits with status 1, without a traceback (`test_cli_reports_failed_commands_without_traceback`). Callers that expect failure pass `check=False` and inspect `.returncode`.
- **Pitfall: the echoed command is not shell-quoted.** `" ".join(cmd)` does not add quotes, so an argument containing spaces or shell characters would not copy-paste correctly into a shell. `shlex.join(cmd)` would quote such arguments. With the current commands this is mostly cosmetic (for example `--format {{.Config.Image}}` pastes fine in bash).
- **Pitfall: the wait can overrun the timeout.** Total time can exceed `timeout_s` by up to one `interval_s` plus the duration of one `check()` call. For a 120 s server-start wait polled every 0.1 s this does not matter; the wait is a guard, not a measurement. The startup time reported by `pas serve` is measured separately with `time.perf_counter()`.
