# D12 study notes: everything, short

Read top to bottom once. Then reread §10 (questions) and §11 (numbers) before the talk.
SIMULATED = from our simulator. MEASURED = from real servers. Never mix them up.

---

## 1. The story in 60 seconds

- AI chat services run many copies of a model server. Traffic jumps suddenly.
- Kubernetes' autoscalers (HPA, KEDA) add servers **after** they see the load.
- A new GPU server needs ~50 s to start. So help arrives ~1 minute late; users wait.
- Usual fix: keep spare servers all day. Expensive.
- **Our idea:** every 5 s, forecast the busiest moment of the next 60 s and order servers for it **now**.
- **Result (SIMULATED, 14 real days):** about **20% fewer server-hours than KEDA** at the same speed.
- **What we learned:** most of the saving comes from the controller design; ML adds a bit more; sudden bursts stay unpredictable.

---

## 2. Basic words

| Word | Meaning |
|---|---|
| LLM | Large language model: the AI that writes answers (like ChatGPT). |
| Model server | Program that runs the LLM and answers requests (we use llama.cpp). |
| Token | Piece of a word (~¾ of a word). Models read and write tokens. |
| Prompt / answer | The question tokens in / the answer tokens out. |
| Prefill | Reading the whole prompt. Happens before the first answer token. |
| Decode | Writing the answer, one token at a time. |
| TTFT | Time to first token: how long until the answer starts. |
| TPOT | Time per output token: how fast the answer streams after that. |
| Container | A program packed with everything it needs; runs the same anywhere. |
| Docker | Tool that builds and runs containers. |
| Kubernetes (K8s) | Runs many containers across machines; keeps the right number running. |
| Pod | One running container in Kubernetes (here: one model server). |
| Replica | One copy of the model server. "Server" in the slides. |
| Deployment | K8s object: "keep N identical pods running". Changing N = scaling. |
| Service | K8s object: one address that spreads requests over all pods. |
| kind | Kubernetes running inside Docker on one laptop. |
| Helm | Installs ready-made packages into Kubernetes. |
| Prometheus / Grafana | Collects metrics every few seconds / draws them as dashboards. |
| Autoscaler | Program that decides how many replicas run. |
| Reactive | Decides from the load **now**. |
| Predictive | Decides from the load **expected soon**. |
| Cold start / startup | Time from ordering a server until it can answer (~50 s on GPU). |
| Overprovisioning | Running more servers than needed: paid for, idle. |
| SLO | Service-level objective = the speed target (§5). |
| Server-hour | One server running for one hour. Our cost unit. |
| Trace | Recording of real traffic: arrival time + prompt and answer length of every request. |
| Oracle | Imaginary controller that knows the future. Best possible; nothing real reaches it. |

---

## 3. The two standard autoscalers

**HPA (Horizontal Pod Autoscaler)**, built into Kubernetes:
- Every 15 s: `replicas = ceil(replicas × metric ÷ target)`.
- Ignores changes within 10% of target.
- Grows at most ×2 (or +4) per step.
- Removes a server only after 300 s (5 min) without need.
- "CPU HPA" uses CPU use as the metric. Bad signal: CPU is 62% busy with 1 request, 98% with 4. Busy and overloaded look the same.

**KEDA** = add-on that feeds the HPA a better metric. Here: requests in the system.
- KEDA *creates an HPA underneath*. Same rules. We run one autoscaler at a time, never both.
- Reacts fast (first extra server ~6 s after a load jump, MEASURED; CPU HPA ~38 s), but still after the load arrives.
- Both are **reactive**: neither forecasts.

---

## 4. Our system

**Architecture:** load generator → Kubernetes Service → llama.cpp pods (1–4).
Every 5 s our controller reads request counters → forecaster → decides → `kubectl scale`.
The **same controller code** runs in the simulator and on the real cluster.

**Controller (one line):**
`replicas = ceil( max(forecast, load now) ÷ 3 )`
- **forecast** = busiest moment of the next 60 s (requests in the system).
- **max(…, load now)**: never fewer servers than the load now needs. A wrong forecast can't do worse than reactive.
- **÷ 3**: a server runs 4 requests at once; aim for 3, keep 1 slot spare. KEDA gets the same target, so it's fair.
- **Add servers at once. Remove only after 60 s** of no need (KEDA: 300 s). Forecast covers the next minute, so 60 s is safe.
- Why 60 s ahead: 50 s startup + decision delay.

**Example:** 4 requests now, forecast 7 → max(7,4)=7 → 7÷3=2.33 → 3 servers, ordered now.

---

## 5. How we measure (the SLO and cost)

- **In time** = first token within 5× what that prompt takes on an idle server, **and** each next token ≤ 100 ms.
- **SLO attainment** = share of requests in time (e.g. 98%).
- **Cost** = server-hours, counting starting, serving and finishing time.
- **Fair comparison:** every autoscaler has a knob (KEDA: target per server; ours: forecast safety). Each is run at **all** knob values → a curve of cost vs speed. Then we read: *how many server-hours to get 97 / 98 / 99% in time?* Comparing at one setting each would only compare settings.
- Between tested settings we read the cost off a straight line (interpolation). Never beyond the data.

---

## 6. The data and the simulator

**BurstGPT:** real public trace of an Azure OpenAI chatbot service. File 1 = 61 days, 1.4 M requests. Very bursty (arrivals vary 13× more than random).
- Train on days 0–39. Tune settings on days 40–46. **Test on days 47–60** (316,224 requests), never seen.

**Simulator** (`simulator.py`): replays every recorded request against pretend servers.
- Server speed **MEASURED** on our llama.cpp server (Qwen2.5-0.5B, 4 CPU cores):
  first token = 0.11 s + 4.5 ms × prompt tokens; then 22 ms per token; 4 requests at once; each extra running request slows all by 37%.
- Startup 50 s **ASSUMED** (published GPU cold starts: ~45 s on an A10, 57–85 s on newer vLLM). Also tested 10 and 120 s.
- Event-driven: jumps from event to event. 14 days run in ~1 minute.
- Controllers see metrics up to 5 s old, like real ones.

**Why simulate:** real runs take real time (14 days each) and the laptop's servers share one CPU. Over 100 settings × 14 days on real GPUs = months of GPU time.

---

## 7. The forecaster

- **Predicts:** the busiest moment (requests in system) of the next 60 s.
- **Actually learns the ratio** `log((peak+1)/(now+1))`: "how much bigger than now". Easier than raw numbers; converted back after.
- **25 inputs**, all readable live from counters:
  - load now, its max over 30 s and 2 min (3)
  - arrivals per second over 7 windows, 5 s to 15 min (7)
  - prompt tokens per second, same windows (7)
  - mean prompt length (2), mean answer length of finished requests (3)
  - "implied load" = rate × time one such request takes (3)
- **Model:** gradient-boosted trees (scikit-learn `HistGradientBoostingRegressor`). Many small yes/no trees, each fixing the errors of the ones before.
- **Quantile loss (pinball loss):** the 0.9 model learns to be high enough 90% of the time. Too low costs 0.9 per unit, too high costs 0.1. One model per quantile (0.5 … 0.99): **the quantile is the cost-vs-speed dial.**
- **Coverage** = share of time the forecast was high enough. Asked 90%, got 92% on unseen days.
- **Speed:** ~0.1 ms per forecast (we wrote `FastTrees` to walk all trees at once).
- **Final version is trained on live inputs** (§9.5).

---

## 8. Results (in the order of the slides)

All SIMULATED on unseen days 47–60 unless marked.

**8.1 Cost at equal speed** (server-hours, 14 days):

| | 97% | 98% | 99% |
|---|---|---|---|
| Fixed fleet | 1739 | 2738 | 3622 |
| CPU HPA | 718 | 879 | 1157 |
| KEDA (default 300 s wait) | 757 | 807 | 1102 |
| KEDA, best wait (60–600 s tried) | 730 | 807 | 1091 |
| Simple rule, no ML (in our controller) | 655 | 711 | 802 |
| Ours, first version | 615 | 693 | 914 |
| **Ours, final (trained on live inputs)** | **587** | **656** | **850** |
| Ours with an MLP instead of trees | 575 | 654 | 912 |
| Oracle (perfect forecast) | 461 | 463 | 465 |

- Final vs KEDA: **22% / 19% / 23% fewer.** vs KEDA's best wait: 20% / 19% / 22%.
- Any autoscaler beats a fixed fleet by 2–4×.

**8.2 Holds with other random seeds and on new traffic:** see §8.6.

**8.3 Real Kubernetes (MEASURED, first version):**
- 3-min demo: 37/37 completed, 36 in time, scaled 1 → 3 → back.
- vs KEDA, 2 runs each: in time 79% vs 77%; average servers 1.99 vs 1.72 (**16% more**); second server ready at **87 s vs 136 s**.
- No saving on the laptop: its servers share one CPU (4 servers give only 1.3× the output of 1), so extra servers barely help. The laptop proves the code works; the saving is the simulated result.

**8.4 Startup time** (first version, vs KEDA at 97%): 10 s → 9% saved, 50 s → 19%, 120 s → 28%. **Slower starts → prediction pays more.**

**8.5 Later traffic, model not retrained** (first version): 6 weeks later 11–15% saved. 7 months later: no saving (traffic got much burstier); retrained → reliable again (92%). **Must retrain regularly.**

**8.6 Robustness (final version, % fewer server-hours than KEDA at 97 / 98 / 99%):**

| Run | 97% | 98% | 99% |
|---|---|---|---|
| Main (seed 0) | 22 | 19 | 23 |
| Seed 1 | 22 | 21 | 29 |
| Seed 2 | 24 | 18 | 24 |
| 6 weeks later, not retrained (file 2, days 78–91) | 18 | 17 | 17 |

- Seed = the random part of the simulation (each server's startup time). Same ranking every time.
- MLP vs trees, all 3 seeds: tie at 97–98%; MLP worse at 99% (862 vs 808, 910 vs 848).
- Simple rule beats the model at 99% in all 3 seeds (795 vs 808, 804 vs 848).
- **New: on traffic 6 weeks later, the model beats the simple rule at every level** (1245/1271/1382 vs 1430/1434/1469: 13 / 11 / 6% fewer). So ML is worth more when traffic shifts. Possible reason (untested): that traffic is ~2× heavier, and a fixed added margin fits it worse.

---

## 9. Everything we tried, and what it showed

**9.1 Tuning KEDA's wait (60/120/180/300/600 s).** Best KEDA per level: 730 / 807 / 1091. Ours still clearly cheaper. Answers "did you tune KEDA?".

**9.2 Ours with KEDA's 300 s wait:** 682 / 720 / 834, still 10–24% below KEDA. So the saving is **not just the shorter wait**; the forecast itself matters (~half at 97–98%). Odd detail: at 99% the long wait is even cheaper for us.

**9.3 Simple no-ML rule** = "max load of last 2 min + margin", in our controller: 655 / 711 / 802.
- Already 12–27% below KEDA → **the controller design (forecast a minute ahead, floor at now, 60 s wait) does most of the work.**
- ML (final) beats it at 97–98% by 10% / 8%; **loses at 99%** (850 vs 802). Same with seeds 1 and 2.
- But on traffic 6 weeks later, ML beats it at every level by 6–13% (§8.6).
- Our old "92% vs 13%" forecast claim compared a forecast with a safety margin to one without. With the same margin, the simple rule's forecast error is only 6% worse than ours (0.225 vs 0.211).

**9.4 Other forecast models, same data and target** (forecast error, lower = better; quantile 0.9):

| Model | Error | High enough | ms/forecast |
|---|---|---|---|
| No model (next minute = now) | 1.402 | 12.7% | 0 |
| Now × 3 (tuned margin) | 0.400 | 91.0% | 0 |
| Max last 2 min + 1.33 | 0.225 | 92.8% | 0 |
| Linear | 0.344 | 86.1% | 0.010 |
| MLP (2 × 64) | 0.212 | 90.5% | 0.031 |
| LSTM (raw 15-min history) | 0.219 | 91.8% | 0.360 |
| **Trees (ours)** | **0.211** | 91.5% | 0.082 |

Then in the controller (cost, §8.1): MLP 575 / 654 / 912 vs trees 587 / 656 / 850. **Tie at 97–98%, trees better at 99%.**

**9.5 Flaw found in our own method: train/serve skew. Fixed.**
- Training used an *ideal* history (every request served at once). Live, the controller sees *real* queues.
- When servers are short, requests wait → "requests in system" looks 34% higher, its 2-min max 50% higher.
- The model read a queue as a coming surge: during queueing it forecast **28.5 when the true peak was 8.75 (3×)** → ordered far too many servers.
- **Fix:** simulate our controller on the training days, record what it really sees, retrain on that. Test days stay unseen.
- Effect: **5–7% fewer server-hours** than the first version (587/656/850 vs 615/693/914). Same in a second seed.
- Lesson: train a controller's model on the inputs it will see when running, not on idealised ones.

**9.6 Time of day + yesterday's load as extra inputs:** no gain (0.2091 → 0.2077).

**9.7 Where forecasts fail:** at surge onsets (load about to jump by ≥3) the "90% safe" forecast is high enough only **~60%** of the time. No model, clock input or deep net fixed it. **Sudden bursts are not visible in load history.** That is the gap to the oracle (465 vs 587–850).

**9.8 GPU check:** with published GPU speeds (A100, 7B model: ~12 ms/token), this trace's traffic fits on one GPU server 99% of the time. So our setting = traffic large relative to one server (bigger models or busier services). Published GPU cold starts (45–85 s) support our 50 s.

**9.9 Why the MLP ties, why not use it, why the LSTM is worse**
- **Same inputs → same patterns.** MLP and trees get the same 25 numbers. Two good models on the same information find the same thing.
- **The easy part is easy for both** (next minute ≈ now + trend). **The hard part is impossible for both** (sudden bursts: ~60% at surge starts for every model).
- **Rounding hides small gains:** forecast ÷ 3, rounded up to whole servers.
- **Why not the MLP?** It works: ties at 97–98% (and on new traffic). Worse at 99% on all 3 seeds. Trees: no scaling, handle missing inputs, never predict outside the training range. Simpler; same result.
- **Why the LSTM is worse:** it gets raw 5-s steps and must learn by itself what the others are handed (15-min rates, averages, lengths). Small, 8 training rounds, untuned, 4× slower. And it hits the same burst wall.
- **One line:** "The remaining error is unpredictable bursts, not model weakness. Better forecasts need new information, not a bigger model."

---

## 10. Questions they can ask (short answers)

**Basics**
- *What is autoscaling?* Changing the number of server copies automatically as traffic changes.
- *Why not just start servers faster?* Loading a model on a GPU takes tens of seconds; you can shorten it, not remove it. Slower start → our saving grows (9 → 19 → 28%).
- *Why not keep spare servers?* That's the expensive option we're trying to beat. Fixed fleet costs 2–4× more.
- *What's KEDA vs HPA?* HPA is built in, scales on CPU. KEDA feeds HPA better metrics (requests waiting). Both reactive.

**Method**
- *Why divide by 3?* A server runs 4 at once; 3 leaves one spare. Same target as KEDA → fair.
- *Why 60 s ahead?* ≈ startup (50 s) + decision delay.
- *Why max(forecast, now)?* Safety floor: a bad forecast can never do worse than reactive.
- *What is a quantile / pinball loss?* 0.9 quantile = value the truth stays below 90% of the time. Pinball loss trains a model to hit that.
- *Why predict a ratio, not the number?* "How much bigger than now" is easier to learn and works at any load level.
- *Why compare at equal speed?* Any autoscaler is cheaper if slower. Only cost at the same speed is fair.
- *What's the oracle?* Our controller with the true future. Best possible bound.

**Results**
- *Is the saving real?* Simulated, with real traffic and measured server speed. Not yet on GPUs.
- *Why did the laptop use more servers?* Laptop servers share one CPU; extra servers barely help there. Laptop proves it works, not the saving.
- *Did you tune KEDA?* Yes: 8 targets × 5 waits (60–600 s). Ours still ~20% cheaper.
- *Is it just the shorter wait?* No: with KEDA's 300 s wait, ours is still 10–24% cheaper.
- *Does it need ML?* A simple rule in our controller gets most of the saving. ML adds ~8–10% at 97–98%, not at 99% on the test days; on new traffic it adds 6–13% at every level. Honest answer: the controller design matters most; ML adds a useful extra.
- *Did you try deep learning?* Yes. LSTM 4% worse forecasts and 4× slower. MLP ties trees, also in the controller.
- *Then why not the MLP?* Equal results. Trees need no scaling, handle missing values, can't predict outside training range, and are simpler to run. Either works.
- *Why is the LSTM worse?* It must learn from raw 5-s steps what our features hand to the other models directly (rates over 15 min, averages). Small data per pattern, tiny net, 8 epochs, no tuning. And the remaining error is unpredictable bursts that no model sees. It's also slower.
- *What was the flaw you fixed?* Train/serve skew (§9.5): trained on ideal inputs, ran on real queued ones; fixed by training on recorded live inputs: 5–7% cheaper.
- *Why is the oracle so much better?* Sudden bursts aren't predictable from load history (forecasts only ~60% right at surge onsets). Needs new information, not a bigger model.
- *Does it hold on new traffic?* 6 weeks later yes: 17–18% fewer than KEDA, not retrained. 7 months later (first version) no saving until retrained.
- *Statistical confidence?* Same ordering across 3 random seeds and on unseen traffic (§8.6). One 14-day test period, so treat exact % as estimates.

**Scope**
- *Vision models?* Not tested. The controller only needs request counts; inputs would change (image size instead of tokens).
- *Why no GPU / cloud?* No budget. Real 14-day replays × 100+ settings = months of GPU time. Next step: calibrate the simulator on one cloud GPU for a few hours.
- *Is a CPU a fair test?* The comparison is fair (all autoscalers on the same simulated servers). Absolute numbers need GPU confirmation.
- *What would you do next?* Calibrate on a GPU; test an image model; retrain automatically; find signals that warn of bursts (e.g. users starting sessions).
- *What's new vs papers?* Forecasting one startup ahead with a quantile dial and request lengths for LLM serving; a fair equal-speed test against tuned HPA/KEDA, simple rules and deep nets; and the train/serve-skew fix.

---

## 11. Numbers to remember

| | |
|---|---|
| Saving vs KEDA (final) | **22 / 19 / 23%** at 97 / 98 / 99% in time |
| Server-hours, final vs KEDA | 587 / 656 / 850 vs 757 / 807 / 1102 |
| Simple rule (no ML) | 655 / 711 / 802 |
| Oracle | ~465 |
| Forecast high enough | 92% (asked 90%); ~60% at surge onsets |
| Train/serve skew | forecast 3× too high when queueing; fix saves 5–7% |
| Deep learning | MLP ties; LSTM 4% worse, 4× slower |
| Startup sensitivity | 9 / 19 / 28% at 10 / 50 / 120 s |
| Seeds 1, 2 | 18–29% fewer than KEDA |
| Later traffic | 6 weeks: 17–18% (final model); 7 months: none until retrained |
| Real cluster (MEASURED) | 2nd server 87 s vs KEDA 136 s; 1.99 vs 1.72 servers; 79% vs 77% in time |
| Data | BurstGPT, 61 days; train 0–39, tune 40–46, test 47–60 (316,224 requests) |
| Server (MEASURED) | 0.11 s + 4.5 ms/prompt token; 22 ms/token; 4 at once; +37% slowdown each |
| Startup (ASSUMED) | 50 s |
| Controller | every 5 s; ceil(max(f, now)/3); remove after 60 s |

---

## 12. Who says what

**Mujtabaa (1–4):** title → problem (servers arrive 1 min late) → what others did (react, or forecast with hand-set margin) → how ours differs.
**Nanditha (5–9):** architecture → control loop + example → forecaster → how we test → choosing the forecaster (models table).
**Saad (10–15):** the flaw we found and fixed → cost result → real cluster → robustness → what it means → conclusion.

Hand-overs are written in the speaker notes. Each of you: read your slides' notes and the questions above.

---

## 13. Commands

```
cd ~/predictive-autoscaling/D12
uv run python -m autoscaler report         # results table (instant)
uv run python -m autoscaler simulate       # one 14-day simulation (~1 min)
uv run python -m autoscaler demo --minutes 3   # REAL cluster (check pods first, see kubernetes/README.md)
uv run pytest -q                           # the tests
```
Experiments: `ablations`, `compare-models`, `train-live`, `train-mlp`, `robustness` (see README).
