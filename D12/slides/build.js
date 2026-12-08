// Builds the slides. Usage (from this folder):  npm install pptxgenjs && PPTX_SKILL=<pptx skill folder> node build.js
// Output: ../docs/Predictive-Autoscaling-D12.pptx. Charts come from ../docs/figures (made by `python -m autoscaler benchmark`).
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const FIG = path.resolve(__dirname, "../docs/figures");
const OUT = path.resolve(__dirname, "../docs/Predictive-Autoscaling-D12.pptx");

const THEME = {
  name: "Predictive Autoscaling",
  headFontFace: "Calibri",
  bodyFontFace: "Calibri",
  colors: {
    dk1: "14213D", lt1: "FFFFFF", dk2: "465066", lt2: "F3F5F9",
    accent1: "1F5FAE", accent2: "B8480F", accent3: "F0A070", accent4: "C9D3E6",
    accent5: "1D2D50", accent6: "DFE3EA", hlink: "1F5FAE", folHlink: "465066",
  },
};

const pres = new pptxgen();
pres.layout = "LAYOUT_WIDE"; // 13.333 x 7.5 in
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "Predictive autoscaling for containerized LLM services";
pres.author = "Project D12";
const C = pres.SchemeColor;

const W = 13.333, M = 0.6, CW = W - 2 * M; // slide width, margin, content width
const TOP = 1.75;                           // where content starts under a title

function layout(name, dark) {
  pres.defineSlideMaster({
    title: name,
    background: { color: dark ? THEME.colors.dk1 : THEME.colors.lt1 },
    objects: [
      { placeholder: { options: { name: "title", type: "title", x: M, y: 0.45, w: CW, h: 1.2, fontSize: 32, bold: true,
                                  color: dark ? C.background1 : C.text1, valign: "top", margin: 0 }, text: "" } },
      { placeholder: { options: { name: "body", type: "body", x: M, y: 6.85, w: CW - 0.8, h: 0.35, fontSize: 11,
                                  color: dark ? C.accent4 : C.text2, valign: "middle", margin: 0 }, text: "" } },
    ],
    slideNumber: { x: W - M - 0.5, y: 6.85, w: 0.5, h: 0.35, fontSize: 11, color: dark ? THEME.colors.accent4 : THEME.colors.dk2, align: "right" },
  });
}
layout("LIGHT", false);
layout("DARK", true);

let section = "";
function slide(dark, title, footer, notes) {
  const s = pres.addSlide({ masterName: dark ? "DARK" : "LIGHT", sectionTitle: section });
  s.addText(title, { placeholder: "title" });
  s.addText(footer, { placeholder: "body" });
  s.addNotes(notes);
  return s;
}

// A card: tinted rounded box with an optional small label, a heading and a paragraph.
function card(s, x, y, w, h, o) {
  const dark = !!o.dark;
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: dark ? C.text1 : C.background2 },
                                              line: { color: dark ? C.text1 : C.accent6, width: 0.75 }, objectName: "card" });
  const runs = [];
  if (o.kicker) runs.push({ text: o.kicker, options: { fontSize: 13, bold: true, color: dark ? C.accent3 : (o.kickerColor || C.accent1), breakLine: true } });
  if (o.big) runs.push({ text: o.big, options: { fontSize: o.bigSize || 40, bold: true, color: o.bigColor || C.accent1, breakLine: true } });
  if (o.head) runs.push({ text: o.head, options: { fontSize: 17, bold: true, color: dark ? C.background1 : (o.headColor || C.text1), breakLine: true } });
  if (o.body) runs.push({ text: o.body, options: { fontSize: 14, color: dark ? C.accent4 : C.text2 } });
  s.addText(runs, { x: x + 0.2, y: y + 0.15, w: w - 0.4, h: h - 0.3, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true, objectName: "card text" });
}

function para(s, runs, x, y, w, h, size) {
  s.addText(runs, { x, y, w, h, fontSize: size || 16, color: C.text2, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true });
}

function table(s, rows, x, y, w, colW, size) {
  const head = THEME.colors.lt2, ink = THEME.colors.dk1;
  const data = rows.map((r, i) => r.map((cell, j) => {
    const bold = i === 0 || (typeof cell === "object" && cell.bold);
    const text = typeof cell === "object" ? cell.text : cell;
    return { text, options: { bold, color: ink, align: j === 0 ? "left" : (colW.length > 2 ? "right" : "left"),
                              fill: { color: i === 0 ? head : "FFFFFF" } } };
  }));
  s.addTable(data, { x, y, w, colW, fontSize: size || 14, border: { type: "solid", color: THEME.colors.accent6, pt: 0.75 },
                     margin: [0.06, 0.1, 0.06, 0.1], valign: "middle" });
}

function chart(s, file, alt, x, y, w) {
  s.addImage({ path: path.join(FIG, file), x, y, w, h: w * 0.6, altText: alt });
}

// ---------------------------------------------------------------- 1 cover
section = "The problem and what we built";
pres.addSection({ title: section });
{
  const s = pres.addSlide({ masterName: "DARK", sectionTitle: section });
  s.addText("PROJECT D12", { x: M, y: 0.9, w: CW, h: 0.4, fontSize: 14, bold: true, color: C.accent3, charSpacing: 3, margin: 0, isTextBox: true });
  s.addText("Predictive autoscaling for containerized LLM services", { placeholder: "title", y: 2.0, h: 2.2, fontSize: 48 });
  s.addText("A controller that orders replicas for the load forecast one startup time ahead, benchmarked against Kubernetes HPA and KEDA on real bursty traffic.",
            { x: M, y: 4.35, w: 9.5, h: 1.2, fontSize: 20, color: C.accent4, margin: 0, valign: "top", isTextBox: true });
  s.addText("Docker · Kubernetes · llama.cpp · BurstGPT trace", { placeholder: "body" });
  s.addNotes("Opening. One sentence on what the project is: a predictive autoscaler for LLM model servers on Kubernetes, with a forecasting module, and a benchmark against the two standard reactive autoscalers. Everything shown is either measured on a real cluster or simulated with a simulator calibrated on those measurements; each slide says which.");
}

// ---------------------------------------------------------------- problem statement
{
  const s = slide(false, "The problem statement", "Project D12, as assigned",
    "This is the problem statement as assigned, word for word. Four deliverables: a predictive controller, a forecasting module, a benchmark against reactive HPA or KEDA, and a cost-latency analysis. The next slides take them in order. One note on scope: the title names LLM and vision model services. This work is on LLM services. The controller and the benchmark do not depend on the kind of model, but the sequence-length features are specific to LLMs, and no vision model was tested.");
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: M, y: TOP, w: CW, h: 4.75, rectRadius: 0.08, fill: { color: C.background2 }, line: { color: C.accent6, width: 0.75 }, objectName: "statement box" });
  s.addText([
    { text: "D 12. Predictive Autoscaling for Containerized LLM and Vision Model Services", options: { fontSize: 20, bold: true, color: C.text1, breakLine: true } },
    { text: "Problem statement: ", options: { fontSize: 16, bold: true, color: C.text1 } },
    { text: "Design a predictive autoscaling framework for Docker and Kubernetes-based model services that anticipates workload surges and scales replicas proactively while minimizing cold-start and overprovisioning costs.", options: { fontSize: 16, color: C.text2, breakLine: true } },
    { text: "Key deliverables:", options: { fontSize: 16, bold: true, color: C.text1, breakLine: true } },
    { text: "A predictive autoscaling controller for model-serving deployments.", options: { fontSize: 16, color: C.text2, bullet: true, breakLine: true } },
    { text: "A forecasting module using request-rate and sequence-length features.", options: { fontSize: 16, color: C.text2, bullet: true, breakLine: true } },
    { text: "A benchmark against reactive HPA or KEDA baselines.", options: { fontSize: 16, color: C.text2, bullet: true, breakLine: true } },
    { text: "A cost-latency analysis under bursty production traffic.", options: { fontSize: 16, color: C.text2, bullet: true } },
  ], { x: M + 0.35, y: TOP + 0.25, w: CW - 0.7, h: 4.25, valign: "top", margin: 0, paraSpaceAfter: 10, isTextBox: true });
}

// ---------------------------------------------------------------- 2 problem
{
  const s = slide(false, "A reactive autoscaler is always one startup late",
    "Problem statement D12 · startup time of GPU replicas from the literature",
    "The core problem in one picture. A reactive autoscaler, HPA or KEDA, sizes the fleet for the load it sees now. But a new replica only helps after it has started, which on a GPU is tens of seconds to minutes. So during a surge the system is always behind by the detection delay plus the startup time. The two ways to pay for this: latency violations if you run lean, or idle replicas if you keep a safety margin. Our project is about ordering capacity for the load that is coming, not the load that is here.");
  const steps = [
    { kicker: "0 s", head: "A burst of requests arrives", body: "Real LLM traffic is bursty: arrivals in the trace we use vary 13 times more than random arrivals would." },
    { kicker: "up to 15 s", head: "The autoscaler notices", body: "Kubernetes’ HPA reads its metric once per 15 s and sizes the fleet for the load it sees now." },
    { kicker: "+ about 50 s", head: "New replicas load the model", body: "A GPU replica holds its GPU while loading weights and serves nothing yet." },
    { kicker: "about 1 min", head: "Capacity arrives", body: "Until then requests queue and miss their latency targets.", dark: true },
  ];
  const gap = 0.25, w = (CW - 3 * gap) / 4;
  steps.forEach((st, i) => card(s, M + i * (w + gap), TOP, w, 2.75, st));
  para(s, [{ text: "The usual defence is to keep spare replicas all the time, which is paid for all the time. The task: " },
           { text: "anticipate the surge", options: { bold: true, color: C.text1 } },
           { text: ", so capacity is ordered before it is needed and released when it is not." }], M, 4.9, 11, 1.2, 18);
}

// ---------------------------------------------------------------- 3 built
{
  const s = slide(false, "What we built, against the four deliverables",
    "Every part runs from one command line: uv run python -m autoscaler <command>",
    "How the work maps onto the four deliverables of the problem statement. The design decision worth pointing out is the first card: the autoscaling policy is a plain object that sees an observation and returns a replica count. It does not know whether it is talking to Kubernetes or to the simulator. That is why the benchmark results apply to the same code that runs on the cluster.");
  const items = [
    { kicker: "1 · PREDICTIVE CONTROLLER", head: "One policy, two environments", body: "The same controller code scales a real Kubernetes Deployment and the simulated fleet." },
    { kicker: "2 · FORECASTING MODULE", head: "Peak load one startup time ahead", body: "Quantile regression on request-rate and sequence-length features, judged on days it never saw." },
    { kicker: "3 · BENCHMARK", head: "Against CPU HPA and KEDA", body: "Each policy swept across its own tuning knob, plus a perfect-forecast bound." },
    { kicker: "4 · COST–LATENCY ANALYSIS", head: "Replica-hours at equal SLO attainment", body: "On 14 days of bursty production traffic (BurstGPT), with every setting saved beside every result." },
  ];
  const gap = 0.25, w = (CW - gap) / 2, h = 2.25;
  items.forEach((it, i) => card(s, M + (i % 2) * (w + gap), TOP + Math.floor(i / 2) * (h + gap), w, h, { ...it, kickerColor: C.accent2 }));
}

// ---------------------------------------------------------------- 4 testbed
section = "How it works";
pres.addSection({ title: section });
{
  const s = slide(false, "First, we measured real servers on a laptop",
    "MEASURED on the laptop cluster, 3 runs each",
    "Before any prediction we built a testbed with real model servers and measured the things the simulator would later need. Three findings. One: KEDA reacts in about six seconds, the CPU HPA in about thirty-eight, climbing one replica per sync, because CPU utilization saturates. Two: both keep extra replicas for five minutes after the load is gone, because of Kubernetes' default 300 second wait. Three, the honest one: on a laptop four replicas produce only 1.3 times the tokens of one, because they share the CPU and memory. So the laptop validates the machinery, and the quantitative benchmark runs in a simulator whose replica speed and autoscaler timings come from these measurements.");
  const items = [
    { big: "6 s vs 38 s", head: "to add a server when load rises", body: "KEDA, which counts requests, reacts in 6 s. The CPU-based HPA takes 38 s: a busy server and an overloaded one both show full CPU." },
    { big: "300 s", head: "extra servers kept after the load is gone", body: "Kubernetes waits 5 minutes before removing servers, and pays for them the whole time." },
    { big: "1.3×", head: "the output of four laptop servers vs one", body: "They share one CPU, so adding servers barely helps on a laptop. That is why the cost comparison runs in a simulator." },
  ];
  const gap = 0.25, w = (CW - 2 * gap) / 3;
  items.forEach((it, i) => card(s, M + i * (w + gap), TOP, w, 3.3, it));
  para(s, [{ text: "What runs on the laptop: Kubernetes, AI model servers (llama.cpp), metrics (Prometheus), KEDA, and a tool that replays real recorded traffic." }], M, 5.4, 11.5, 0.9, 16);
}

// ---------------------------------------------------------------- 5 forecast
{
  const s = slide(false, "The forecaster predicts the peak of the next minute",
    "Only signals a controller can read from server or gateway metrics; a running request’s output length is unknown until it ends",
    "What is forecast and from what. The target is the peak number of requests in the system over the next sixty seconds, because that is how long a scale-up takes to help. It is in the same unit KEDA uses, so the two are directly comparable: KEDA divides the load now by a target per replica, we divide the forecast. Features come in two groups, as the problem statement asks. Request rate over several windows, and sequence lengths: a burst of long prompts loads a replica far more than a burst of short ones at the same request rate. Output length is only known when a request finishes, so we use the lengths of recently finished requests. The model is gradient-boosted trees with a quantile loss. The quantile is the knob: a 0.9 model is trained to be above the true peak 90 percent of the time. We fit on the first forty days and test on the last fourteen, which the models never saw.");
  para(s, [{ text: "Target: ", options: { bold: true, color: C.text1 } },
           { text: "the highest number of requests in the system during the next 60 s (replica startup plus decision delay), in the same unit KEDA scales on." }], M, TOP, 11.5, 0.9, 18);
  const lists = [
    { head: "Request-rate features", headColor: C.accent1, items: ["arrivals per second over 7 windows, 5 s to 15 min", "requests in the system now", "their recent maximum"] },
    { head: "Sequence-length features", headColor: C.accent2, items: ["prompt tokens per second, mean prompt length", "mean output length of recently finished requests", "the offered load these imply"] },
    { head: "Model", dark: true, items: ["gradient-boosted trees, quantile loss", "one model per quantile: the cost–latency knob", "fitted on days 0–39, tested on days 47–60"] },
  ];
  const gap = 0.25, w = (CW - 2 * gap) / 3, y = 2.95, h = 3.3;
  lists.forEach((l, i) => {
    const x = M + i * (w + gap);
    s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: l.dark ? C.text1 : C.background2 },
                                                line: { color: l.dark ? C.text1 : C.accent6, width: 0.75 }, objectName: "card" });
    s.addText(l.head, { x: x + 0.2, y: y + 0.15, w: w - 0.4, h: 0.45, fontSize: 17, bold: true, color: l.dark ? C.background1 : l.headColor, margin: 0, isTextBox: true });
    s.addText(l.items.map((t, k) => ({ text: t, options: { bullet: true, breakLine: k < l.items.length - 1 } })),
              { x: x + 0.2, y: y + 0.7, w: w - 0.4, h: h - 0.9, fontSize: 14, color: l.dark ? C.accent4 : C.text2, valign: "top", margin: 0, paraSpaceAfter: 8, isTextBox: true });
  });
}

// ---------------------------------------------------------------- 6 accuracy
{
  const s = slide(false, "On 14 days it never saw, the forecast can be trusted",
    "Tested on days 47–60 of the traffic, which the model never saw",
    "Does the forecaster work on data it has not seen? Two numbers. The 0.9 quantile model covers the true peak 92 percent of the time on the test days, so the quantile means what it says. And the reactive assumption, that the next minute looks like now, covers the peak only 13 percent of the time; its error is two to twenty times larger. The sequence-length features help a little: 3 percent lower error at the 0.9 quantile, 11 percent at 0.99. I will come back to what that is worth in replicas.");
  s.addText([{ text: "92%", options: { fontSize: 44, bold: true, color: C.accent2, breakLine: true } },
             { text: "of the time the forecast was high enough. We asked it to be high enough 90% of the time, so its safety margin means what it says.", options: { fontSize: 15, color: C.text2 } }],
            { x: M, y: TOP, w: 5.2, h: 1.55, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "13%", options: { fontSize: 44, bold: true, color: C.accent1, breakLine: true } },
             { text: "is how often “the next minute will be like now” is high enough. That is what KEDA assumes.", options: { fontSize: 15, color: C.text2 } }],
            { x: M, y: 3.45, w: 5.2, h: 1.75, margin: 0, valign: "top", isTextBox: true });
  para(s, [{ text: "Adding question and answer lengths makes the forecast 3–11% more accurate." }], M, 5.25, 5.2, 0.8, 15);
  chart(s, "forecast.png", "Bar chart of forecast error per quantile on the held-out days: assuming the load stays as now gives 0.8 to 1.5 requests; the forecasters give 0.33 falling to 0.06, with the sequence-length features slightly lower at every quantile", 6.3, TOP, 6.4);
}

// ---------------------------------------------------------------- 7 controller
{
  const s = slide(true, "The controller is one line of arithmetic",
    "The same policy object runs in the simulator and on the cluster; removed replicas drain their requests first",
    "The controller itself is deliberately simple. Replicas equals the ceiling of the larger of two numbers, the forecast peak and the load now, divided by how many requests one replica should hold. Three rules around it. The current load is a floor, so a bad forecast can make us spend more but never do worse than a reactive autoscaler on the same signal. Scale-up is immediate, scale-down waits sixty seconds, because the forecast already covers the next minute, where Kubernetes waits five. And it decides every five seconds instead of fifteen. All the intelligence is in the forecast and in the choice of quantile.");
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: M, y: TOP, w: CW, h: 1.5, rectRadius: 0.08, fill: { color: C.accent5 }, line: { color: C.accent5, width: 0.75 }, objectName: "formula box" });
  s.addText([{ text: "replicas = ⌈ max( " }, { text: "forecast peak of the next 60 s", options: { color: C.accent3 } }, { text: ", load now ) ÷ target per replica ⌉" }],
            { x: M + 0.3, y: TOP, w: CW - 0.6, h: 1.5, fontSize: 26, color: C.background1, valign: "middle", margin: 0, isTextBox: true });
  const rules = [
    ["Never worse than reactive", "The load already in the system is a floor, so a wrong forecast cannot leave it below what KEDA would order."],
    ["Up at once, down after 60 s", "Scale-up is immediate. A replica goes only when no forecast of the last minute needed it, against Kubernetes’ 300 s."],
    ["Decides every 5 s", "On each new metric sample. On Kubernetes it sets the Deployment’s replica count, the number an HPA would set."],
  ];
  const gap = 0.4, w = (CW - 2 * gap) / 3;
  rules.forEach((r, i) => s.addText([{ text: r[0], options: { fontSize: 18, bold: true, color: C.accent3, breakLine: true } },
                                     { text: r[1], options: { fontSize: 14, color: C.accent4 } }],
                                    { x: M + i * (w + gap), y: 3.75, w, h: 2.4, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true }));
}

// ---------------------------------------------------------------- 8 setup
section = "Results";
pres.addSection({ title: section });
{
  const s = slide(false, "How the benchmark is kept fair",
    "SIMULATED benchmark · controller settings were checked on separate validation days (40–46), not on the test days",
    "Before the result, how we tried to keep it honest. The traffic is a real production trace, replayed as recorded. The test period is the last fourteen days, which the forecaster never saw. The simulated replica has the speed we measured on our real server; the one assumed number is the fifty second startup. The baselines are not strawmen: every policy has a knob that trades cost for latency, so each one is swept across its knob and we compare whole curves. KEDA is run at both the default 300 second window and a 60 second window. And the oracle, our controller with a perfect forecast, shows how much better any forecaster could do. One caveat I will repeat on the result slides: this benchmark is simulated.");
  table(s, [
    ["Choice", "What we did"],
    ["Traffic", "BurstGPT: 61 days of an Azure OpenAI service, 1.4 million requests, replayed unscaled"],
    ["Test data", "The last 14 days (316,000 requests); the forecaster never saw them"],
    ["Replica", "Speed fitted to our measured llama.cpp server; 50 s startup assumed, as on a GPU"],
    ["Latency target", "First token within 5× the unloaded time for that prompt; 100 ms per output token"],
    ["Baselines", "Static, CPU HPA, KEDA at two scale-down windows, EWMA with a confidence bound"],
    ["Tuning", "Every policy is run across its own knob and compared as a curve, not at one setting"],
    ["Upper bound", "An oracle: our controller given the true future load"],
  ], M, TOP, CW, [2.4, CW - 2.4], 14);
  para(s, [{ text: "Kubernetes’ HPA is re-implemented from its documented algorithm: 15 s sync, 10% tolerance, rate limits, stabilization windows." }], M, 5.75, 11.5, 0.8, 15);
}

// ---------------------------------------------------------------- 9 result
{
  const s = slide(false, "Same latency, 14–19% fewer replica-hours than KEDA",
    "SIMULATED · 316,000 requests, held-out days 47–60 · replica speed measured, 50 s startup assumed",
    "The main result. The chart has cost on the vertical axis and SLO violations on the horizontal, so lower-left is better. Each line is one policy across its knob. Our controller, in orange, is below every reactive baseline across the range. Reading the curves at equal SLO attainment gives the table: at 98 percent, KEDA needs 807 replica-hours and we need 693, 14 percent fewer; 19 percent at 97 and 17 percent at 99. Against the best reactive policy at each level the saving is 14 to 17 percent. Two more things to notice. Any autoscaler beats a static fleet by a factor of two to four. And the oracle, the dashed line, is at about 465: our forecaster recovers between a third and a half of the gap between KEDA and a perfect forecast. This is simulated, as the footer says.");
  table(s, [
    ["Requests in SLO", "97%", "98%", "99%"],
    ["Static fleet", "1739", "2738", "3622"],
    ["CPU HPA", "718", "879", "1157"],
    ["KEDA", "757", "807", "1102"],
    [{ text: "Predictive (ours)", bold: true }, { text: "615", bold: true }, { text: "693", bold: true }, { text: "914", bold: true }],
    ["Oracle (bound)", "461", "463", "465"],
  ], M, TOP, 5.3, [2.3, 1.0, 1.0, 1.0], 14);
  para(s, [{ text: "Replica-hours over 14 days, read off each policy’s curve at the same SLO attainment. Against KEDA: 19%, 14% and 17% fewer." }], M, 4.6, 5.3, 1.3, 15);
  chart(s, "frontier.png", "Line chart of cost in replica-hours against the share of requests violating the SLO, one curve per policy. The predictive controller's curve lies below KEDA, CPU HPA and EWMA-UCB at every violation level; the oracle's line is far lower, near 465 replica-hours", 6.3, TOP, 6.4);
}

// ---------------------------------------------------------------- 10 surge
{
  const s = slide(false, "Where the saving comes from: one surge, up close",
    "SIMULATED · each policy at its setting nearest 98% SLO attainment · the fleet limit is 64 replicas",
    "To see why the numbers come out this way, here are forty minutes around the biggest surge in the test days. The dashed line is the oracle, which needs about twenty replicas. Both real policies are surprised: the surge starts from almost nothing, a queue builds, and both order the maximum of 64. The difference is afterwards. Our controller is back near twenty within four minutes, because its forecast says the load is falling. KEDA holds 64 replicas for eight minutes, because Kubernetes only scales down after 300 seconds without need. So most of the saving is on the way down, not on the way up. That is an honest and slightly surprising finding: prediction pays mostly by releasing capacity safely, less by anticipating bursts, which stay hard to predict.");
  chart(s, "surge.png", "Step chart of replicas held over 40 minutes around the largest surge. Both KEDA and the predictive controller jump to the 64-replica limit at minute 15; the predictive controller is back near 20 replicas within 4 minutes, while KEDA holds 64 for 8 minutes. The oracle needs about 20.", M, TOP, 6.4);
  const pts = [
    ["It lets go sooner", C.accent2, "Back near the needed 20 replicas within 4 minutes. KEDA holds the maximum for 8, because Kubernetes waits 300 s before it scales down."],
    ["It orders a little earlier", C.accent2, "A 5 s decision loop and a forecast, against a 15 s sync on the present load."],
    ["Both still overshoot", C.text1, "Neither saw the surge coming, so a queue built and both ordered three times what the oracle needed."],
  ];
  pts.forEach((p, i) => s.addText([{ text: p[0], options: { fontSize: 18, bold: true, color: p[1], breakLine: true } }, { text: p[2], options: { fontSize: 14, color: C.text2 } }],
                                  { x: 7.4, y: TOP + i * 1.5, w: W - M - 7.4, h: 1.4, valign: "top", margin: 0, paraSpaceAfter: 4, isTextBox: true }));
}

// ---------------------------------------------------------------- 11 ablation
{
  const s = slide(false, "Two checks on the result",
    "SIMULATED · same held-out days · at 10 s startup both policies’ cheapest settings already exceed 97%",
    "Two checks. First, if the saving really comes from buying back startup time, it should grow when replicas start more slowly, and it does: 9 percent at ten seconds, 19 at fifty, 28 at two minutes. With fast-starting replicas there is little to predict. Second, the ablation the problem statement implies: what do sequence-length features add over request rate? Honestly, not much on this trace: six percent fewer replica-hours at the strictest target, one percent at 98. Request rate carries most of the signal. I report that as it is; on a workload where request sizes vary more by time of day, I would expect more.");
  s.addText("Slower startup, larger saving", { x: M, y: TOP, w: 5.3, h: 0.4, fontSize: 18, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["Replica startup", "KEDA", "Ours", "Fewer"], ["10 s", "544", "492", "9%"], ["50 s", "757", "615", "19%"], ["120 s", "1202", "862", "28%"]],
        M, TOP + 0.5, 5.3, [2.3, 1.0, 1.0, 1.0], 14);
  para(s, [{ text: "Replica-hours at 97% SLO attainment. The forecaster is refitted for each startup time." }], M, 4.1, 5.3, 0.6, 13);
  s.addText("Sequence lengths help a little", { x: M, y: 4.85, w: 5.3, h: 0.4, fontSize: 18, bold: true, color: C.text1, margin: 0, isTextBox: true });
  para(s, [{ text: "6% fewer replica-hours at 99% attainment (914 against 968), 1% at 98%. Most of the signal is in the request rate." }], M, 5.3, 5.3, 1.0, 15);
  chart(s, "ablation.png", "Line chart of cost against SLO violations for the predictive controller with request-rate features only and with sequence-length features added. The two curves nearly coincide, the sequence-length curve slightly lower below 1.5% violations", 6.3, TOP, 6.4);
}

// ---------------------------------------------------------------- 12 real
{
  const s = slide(false, "On real Kubernetes it runs, but the laptop shows no saving",
    "MEASURED on the laptop cluster · 2 runs each · KEDA’s own two runs differed: 80% and 74%",
    "Did we run it for real? Yes. This is the same controller code driving a real Kubernetes Deployment of llama.cpp servers, against real KEDA, on the same twenty minutes of the trace, two runs each in alternating order. The chart shows it doing what it is designed to do: it orders the second replica 49 seconds earlier, goes higher during the burst, and lets go sooner at the end. All requests completed. But I want to be straightforward about the numbers: on the laptop it used 16 percent more replicas than KEDA, and the latency difference, 79 against 77 percent, is smaller than the difference between KEDA's own two runs. The reason is the one from the testbed slide: laptop replicas share one CPU, so most misses here are slow token generation, which more replicas do not fix. Headroom that pays on independent hardware is pure cost here. So this slide proves the machinery; the size of the saving is the simulated result, and confirming it needs GPUs.");
  chart(s, "real_cluster.png", "Step chart of pods held over 26 minutes on the real cluster. The predictive controller goes from 1 to 2 pods within a minute and reaches 4 twice in the first 8 minutes; KEDA goes to 2 pods after about a minute and a half and stays there. Near the end KEDA holds 2 pods about 3 minutes longer.", M, TOP, 6.4);
  const x = 7.4, w = W - M - x;
  table(s, [["2 runs each", "KEDA", "Ours"], ["Requests in SLO", "77%", "79%"], ["Mean replicas", "1.72", "1.99"], ["2nd replica ready", "136 s", "87 s"]], x, TOP, w, [w - 2.2, 1.1, 1.1], 14);
  para(s, [{ text: "It works: ", options: { bold: true, color: C.text1 } }, { text: "the same controller code scaled a real Deployment, ordered capacity 49 s earlier and released it sooner. All 512 requests completed." }], x, 3.75, w, 1.1, 14);
  para(s, [{ text: "It did not pay here: ", options: { bold: true, color: C.text1 } }, { text: "16% more replicas for a latency difference inside the run-to-run spread. Laptop replicas share one CPU, so extra replicas barely speed up token generation." }], x, 4.95, w, 1.4, 14);
}

// ---------------------------------------------------------------- 13 limits
section = "Limits and conclusion";
pres.addSection({ title: section });
{
  const s = slide(false, "What these results do not show",
    "Every number reruns identically from config.yaml and its fixed seed",
    "The limits, stated plainly. The headline savings come from a simulator. Its replica speed and the autoscaler timings are measured, but on a CPU server, and the GPU-like startup time is an assumption. And the model ages: on the same service's traffic six weeks later the saving held, eleven to fifteen percent, but seven months later it was gone until we retrained, and even then it paid only at the strictest target. The replica model is simple. And the real-cluster run shows the controller works, not how much it saves. Finally, even our best forecaster is far from the oracle: bursts that start from nothing cannot be predicted from load metrics, so there is real room for better signals.");
  const items = [
    { head: "The savings are simulated", body: "Replica speed is measured on a CPU server; the 50 s startup and independent replicas are assumed. No GPU was used." },
    { head: "The model ages", body: "On the same service's later traffic the saving held 6 weeks on (11–15%), but 7 months on it was gone until retrained." },
    { head: "A simple replica model", body: "Requests share a replica evenly. A long prompt stalling its neighbours, which we measured on the CPU, is not modelled." },
    { head: "The real-cluster run is small", body: "It proves the controller works on Kubernetes. On a laptop it cannot confirm the size of the savings." },
  ];
  const gap = 0.25, w = (CW - gap) / 2, h = 1.65;
  items.forEach((it, i) => card(s, M + (i % 2) * (w + gap), TOP + Math.floor(i / 2) * (h + gap), w, h, it));
  para(s, [{ text: "Sudden bursts stay unpredictable from metrics alone: the oracle shows how much a better forecast could still gain." }], M, 5.75, 11.5, 0.8, 16);
}

// ---------------------------------------------------------------- conclusion
{
  const s = slide(true, "Conclusion", "Project D12 · predictive autoscaling for containerized LLM services",
    "To close, the four deliverables and what each showed. The controller exists and runs unchanged in the simulator and on Kubernetes. The forecaster is calibrated on days it never saw. In the benchmark, at equal latency, the controller needs 14 to 19 percent fewer replica-hours than KEDA, simulated. And the cost-latency analysis says where that comes from: mostly from releasing replicas sooner, more with slower startup, and that a perfect forecast would save far more. On the real laptop cluster it works and does not save, because the replicas share one CPU. That is the honest state of the project.");
  const points = [
    ["Predictive controller", "One policy, unchanged in the simulator and on real Kubernetes, where it started and removed real pods."],
    ["Forecasting module", "Calibrated on 14 unseen days: its 0.9 quantile covers the true peak 92% of the time. Sequence-length features add 1–6%."],
    ["Benchmark against HPA and KEDA", "Simulated, at equal latency: 14–19% fewer replica-hours than KEDA, and 28% with a 120 s startup."],
    ["Cost–latency analysis", "The saving is mostly on the way down. A perfect forecast would need about 465 replica-hours where we need 615–914. On the laptop, where replicas share one CPU, there was no saving."],
  ];
  points.forEach((pt, i) => {
    const y = 1.55 + i * 1.28;
    s.addText(String(i + 1), { x: M, y, w: 0.7, h: 1.1, fontSize: 32, bold: true, color: C.accent3, valign: "top", margin: 0, isTextBox: true });
    s.addText([{ text: pt[0], options: { fontSize: 19, bold: true, color: C.background1, breakLine: true } }, { text: pt[1], options: { fontSize: 14, color: C.accent4 } }],
              { x: M + 0.8, y, w: CW - 0.8, h: 1.15, valign: "top", margin: 0, paraSpaceAfter: 3, isTextBox: true });
  });
}

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("written " + OUT);
})();
