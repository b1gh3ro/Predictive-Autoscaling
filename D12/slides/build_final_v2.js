// Version 2 of the final deck: same slides 1–8, results rewritten after the extra experiments (tuned KEDA,
// a no-ML rule, MLP and LSTM, the train/serve-skew fix, more seeds).
// Builds the final presentation deck (at most 15 slides, as the HoD asked): problem statement, state of the art,
// how our approach differs, architecture, implementation, results, interpretation of results.
// Same look and helpers as build_review.js. Sized for projection: body text 16 pt or more; detail in speaker notes.
// Usage (from this folder):  PPTX_SKILL=<pptx skill folder> node build_final_v2.js
// Output: ../docs/D12-Final-Presentation-v2.pptx. Charts come from ../docs/figures.
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const FIG = path.resolve(__dirname, "../docs/figures");
const OUT = path.resolve(__dirname, "../docs/D12-Final-Presentation-v2.pptx");
// Slide 13's numbers: results/robustness.json (python -m autoscaler robustness) and results/ablations*.
const ROBUST = {
  rows: [["Run", "97%", "98%", "99%"],
         ["Main run (seed 0)", "22%", "19%", "23%"],
         ["Seed 1", "22%", "21%", "29%"],
         ["Seed 2", "24%", "18%", "24%"],
         ["6 weeks later, not retrained", "18%", "17%", "17%"]],
  footer: "SIMULATED · left: final model vs default KEDA, at 97 / 98 / 99% in time; later traffic = BurstGPT file 2, days 78–91 · right: first version, 97% in time",
  notes: "Is the result luck? Three checks.\n\nLeft table, the final model against KEDA. The seed changes the random part of the simulation, each server's startup time. With seeds 1 and 2 the saving is 18 to 29 percent, the same as the main run. Then traffic the model never saw: BurstGPT file 2, about six weeks after our training days, with the model not retrained. Still 17 to 18 percent fewer server-hours than KEDA. And there the model beat the simple no-ML rule at every level, by 6 to 13 percent, including 99 percent, so on shifted traffic the learned forecast is worth more than on our test days. One possible reason: that traffic is about twice as heavy, and a fixed added margin fits it worse; we have not tested that reason.\n\nRight table, the startup time, the one number we assumed. With the first version of the model: 10 seconds startup saves 9 percent, 50 seconds 19 percent, 120 seconds 28 percent, at 97 percent in time. The slower the start, the more it pays to know the future.\n\nOne earlier check, also with the first version: seven months later the traffic had become much burstier and there was no saving until we retrained. So the model must be retrained regularly.\n\nLikely question: how many runs is this? Answer: three seeds on the test days and one later period, each a full 14-day simulation per setting, over 120 simulations for this slide alone.",
  takeaway: "Same ranking in every run. On new traffic the model also beats the no-ML rule by 6–13%.",
};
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

// Who presents each slide, and what they say to hand over. Prepended/appended to every slide's speaker notes.
const SPEAKERS = (n) => n <= 4 ? "Mohammed Mujtabaa" : n <= 9 ? "Nanditha Azmera" : "Mohammed Saad";
const HANDOVER = {
  4: "HAND OVER: \"Now Nanditha will show the architecture and how we built it.\"",
  9: "HAND OVER: \"Now Saad will show the results and what they mean.\"",
  15: "CLOSE: \"Thank you. We are happy to take questions.\"",
};
{
  let n = 0;
  const addSlide = pres.addSlide.bind(pres);
  pres.addSlide = (opts) => {
    const s = addSlide(opts), i = ++n, addNotes = s.addNotes.bind(s);
    s.addNotes = (t) => addNotes(`SPEAKER: ${SPEAKERS(i)}\n\n${t}` + (HANDOVER[i] ? `\n\n${HANDOVER[i]}` : ""));
    return s;
  };
}
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "Predictive Autoscaling for Containerized LLM and Vision Model Services: final presentation";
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
  if (o.kicker) runs.push({ text: o.kicker, options: { fontSize: 16, bold: true, color: dark ? C.accent3 : (o.kickerColor || C.accent1), breakLine: true } });
  if (o.big) runs.push({ text: o.big, options: { fontSize: o.bigSize || 40, bold: true, color: o.bigColor || C.accent1, breakLine: true } });
  if (o.head) runs.push({ text: o.head, options: { fontSize: o.headSize || 22, bold: true, color: dark ? C.background1 : (o.headColor || C.text1), breakLine: !!o.body } });
  if (o.body) runs.push({ text: o.body, options: { fontSize: o.bodySize || 18, color: dark ? C.accent4 : C.text2 } });
  s.addText(runs, { x: x + 0.2, y: y + 0.15, w: w - 0.4, h: h - 0.3, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true, objectName: "card text" });
}

function para(s, runs, x, y, w, h, size) {
  s.addText(runs, { x, y, w, h, fontSize: size || 18, color: C.text2, valign: "top", margin: 0, paraSpaceAfter: 6, isTextBox: true });
}

// align: "left" for tables of words; by default columns after the first are right-aligned (numbers).
function table(s, rows, x, y, w, colW, size, align) {
  const head = THEME.colors.lt2, ink = THEME.colors.dk1;
  const data = rows.map((r, i) => r.map((cell, j) => {
    const bold = i === 0 || (typeof cell === "object" && cell.bold);
    const text = typeof cell === "object" ? cell.text : cell;
    return { text, options: { bold, color: ink, align: j === 0 || align === "left" ? "left" : (colW.length > 2 ? "right" : "left"),
                              fill: { color: i === 0 ? head : "FFFFFF" } } };
  }));
  s.addTable(data, { x, y, w, colW, fontSize: size || 18, border: { type: "solid", color: THEME.colors.accent6, pt: 0.75 },
                     margin: [0.06, 0.1, 0.06, 0.1], valign: "middle" });
}

function chart(s, file, alt, x, y, w) {
  s.addImage({ path: path.join(FIG, file), x, y, w, h: w * 0.6, altText: alt });
}

// ---- diagram pieces (native shapes, so they stay editable in PowerPoint)

// A diagram box: heading plus an optional short line under it, centred.
// kind: "ours" (orange edge: what we built), "base" (dashed: the baseline), "k8s" (blue), "dark", or plain.
function box(s, x, y, w, h, head, body, kind, headSize) {
  const styles = {
    ours: { fill: C.background1, line: C.accent2, width: 2, head: C.accent2 },
    base: { fill: C.background1, line: C.text2, width: 1.25, dash: "dash", head: C.text2 },
    k8s:  { fill: C.background2, line: C.accent1, width: 1.25, head: C.accent1 },
    dark: { fill: C.text1, line: C.text1, width: 1, head: C.background1, body: C.accent4 },
  };
  const st = styles[kind] || { fill: C.background2, line: C.accent6, width: 1, head: C.text1 };
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: st.fill },
    line: { color: st.line, width: st.width, dashType: st.dash || "solid" }, objectName: "diagram box" });
  const runs = [{ text: head, options: { fontSize: headSize || 18, bold: true, color: st.head, breakLine: !!body } }];
  if (body) runs.push({ text: body, options: { fontSize: 16, color: st.body || C.text2 } });
  s.addText(runs, { x: x + 0.1, y: y + 0.05, w: w - 0.2, h: h - 0.1, align: "center", valign: "middle", margin: 0,
                    paraSpaceAfter: 3, isTextBox: true, objectName: "diagram box text" });
}

// A straight arrow from (x1, y1) to (x2, y2).
function arrow(s, x1, y1, x2, y2, o = {}) {
  s.addShape(pres.shapes.LINE, {
    x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.abs(x2 - x1), h: Math.abs(y2 - y1),
    flipH: x2 < x1, flipV: y2 < y1, objectName: "arrow",
    line: { color: o.color || C.text2, width: o.width || 2, dashType: o.dash ? "dash" : "solid",
            endArrowType: o.noHead ? "none" : "triangle" },
  });
}

// A small label next to an arrow.
function label(s, text, x, y, w, o = {}) {
  s.addText(text, { x, y, w, h: o.h || 0.35, fontSize: o.size || 16, italic: true, color: o.color || C.text2,
                    align: o.align || "center", valign: "middle", margin: 0, isTextBox: true, objectName: "arrow label" });
}

// ================================================================ 1 title
section = "Problem and state of the art";
pres.addSection({ title: section });
{
  const s = pres.addSlide({ masterName: "DARK", sectionTitle: section });
  s.addText("PROJECT D12 · FINAL PRESENTATION", { x: M, y: 0.9, w: CW, h: 0.4, fontSize: 14, bold: true, color: C.accent3, charSpacing: 3, margin: 0, isTextBox: true });
  s.addText("Predictive Autoscaling for Containerized LLM and Vision Model Services", { x: M, y: 1.55, w: CW, h: 2.3, fontSize: 44, bold: true, color: C.background1, valign: "top", margin: 0, isTextBox: true });
  s.addText("Forecast the next minute of traffic, start servers before the rush: about 20% fewer server-hours than KEDA at the same speed (simulated)",
            { x: M, y: 4.05, w: CW, h: 0.95, fontSize: 20, color: C.accent4, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "Team", options: { bold: true, color: C.accent3, breakLine: true } },
             { text: "Mohammed Mujtabaa (100523733071) · Nanditha Azmera (100523729055) · Mohammed Saad (100523733069)", options: { color: C.background1 } }],
            { x: M, y: 5.1, w: CW, h: 0.9, fontSize: 16, margin: 0, valign: "top", paraSpaceAfter: 4, isTextBox: true });
  s.addText("Centre of Excellence in Artificial Intelligence and Machine Learning, University College of Engineering, Osmania University (UCEOU)", { placeholder: "body" });
  s.addNotes("Introduce the team and the project in one sentence: we built an autoscaler that predicts how busy an AI chatbot service will be in the next minute and starts servers before the rush, instead of after it. Then say the headline result on the slide: at the same answer speed it needs about 20 percent fewer server-hours than KEDA, Kubernetes' standard request-based autoscaler, in simulation on 14 days of real traffic, even when KEDA's settings are tuned. We will also say honestly how much of that comes from the machine learning and how much from the controller design.\n\nThe talk follows seven parts: the problem, what others have done, how ours is different, the architecture, how we built it, the results, and what the results mean.\n\nLikely question: what does autoscaling mean? Answer: automatically changing how many copies of a server are running, so there are enough when traffic is high and few when it is low.");
}

// ================================================================ 2 problem statement
{
  const s = slide(false, "Problem statement",
    "HPA and KEDA, Kubernetes’ two standard autoscalers, are both reactive: they act on the load they see now",
    "Read the assigned problem in one breath, then explain it with the timeline. AI model services run in containers on Kubernetes. The number of server copies, replicas, has to follow the traffic. A burst arrives. Kubernetes' autoscaler checks the load, at most every 15 seconds, and orders servers for the load it sees now. But a new server needs about fifty seconds to load the model before it can answer. So help arrives about a minute later, and meanwhile users wait. Real chatbot traffic is bursty: in the trace we use, arrivals vary 13 times more than random arrivals would, so this happens often.\n\nThe two bad choices at the bottom: run lean and users wait through every surge, or keep spare servers all day and pay for idle GPUs. That trade-off is what the project attacks.\n\nKey words: a replica is one running copy of the model server. Cold start is the time a new replica needs before it can answer. Overprovisioning is keeping more replicas than needed. HPA is the Horizontal Pod Autoscaler, Kubernetes' built-in autoscaler, usually driven by CPU use. KEDA is a popular add-on that scales on other signals, here the number of requests in the system.\n\nLikely question: why not just start servers faster? Answer: loading a large model onto a GPU takes tens of seconds; you can shorten it but not remove it. Our test with different startup times shows the slower the start, the more prediction helps.");
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: M, y: TOP, w: CW, h: 1.65, rectRadius: 0.08, fill: { color: C.background2 }, line: { color: C.accent6, width: 0.75 }, objectName: "statement box" });
  s.addText([
    { text: "D 12, as assigned: ", options: { bold: true, color: C.text1 } },
    { text: "design a predictive autoscaling framework for Docker and Kubernetes-based model services that anticipates workload surges and scales replicas proactively while minimizing cold-start and overprovisioning costs.", options: { color: C.text2 } },
  ], { x: M + 0.3, y: TOP + 0.15, w: CW - 0.6, h: 1.35, fontSize: 20, valign: "middle", margin: 0, isTextBox: true });
  const steps = [
    { kicker: "0 s", head: "A burst arrives" },
    { kicker: "up to 15 s", head: "Autoscaler notices" },
    { kicker: "+ about 50 s", head: "New server loads the model" },
    { kicker: "about 1 min later", head: "Help arrives, late", dark: true },
  ];
  const gap = 0.3, w = (CW - 3 * gap) / 4, y = 3.65, h = 1.45;
  steps.forEach((st, i) => {
    card(s, M + i * (w + gap), y, w, h, { ...st, headSize: 20 });
    if (i < 3) arrow(s, M + i * (w + gap) + w + 0.03, y + h / 2, M + (i + 1) * (w + gap) - 0.03, y + h / 2, { color: C.accent2 });
  });
  card(s, M, 5.35, (CW - gap) / 2, 1.25, { head: "Run lean → users wait", headColor: C.accent2, headSize: 20, body: "a minute of slow answers per surge" });
  card(s, M + (CW + gap) / 2, 5.35, (CW - gap) / 2, 1.25, { head: "Keep spares → pay for idle", headColor: C.accent2, headSize: 20, body: "expensive GPU servers paid for all day" });
}

// ================================================================ 3 state of the art
{
  const s = slide(false, "Current state of research: how others solve it",
    "From our literature survey of 14 papers and 2 tools · [n] = reference number in the survey and report",
    "What exists today, from our literature survey. Read the table top to bottom; the right column is why none of them solves our exact problem.\n\nThe tools in use, Kubernetes HPA and KEDA, react to the load now, so they are late by the startup time. The classic research autoscalers, Roy et al. and CloudScale from 2011, already forecast the load, but as a single number with a safety padding set by hand. Google's Autopilot learns from past usage, but over hours, not the minute-long bursts of a chatbot. Serverless in the Wild, from Microsoft Azure, pre-warms functions by learning their idle times: the closest idea to ours, but for small functions, not large models. MArk scales model serving on a forecast of the request rate, but ignores how long each request is. For LLMs specifically: ServerlessLLM makes models load much faster, which shortens the startup but does not remove it; Llumnix moves running requests between servers to balance them, with no forecast.\n\nLikely question: has anyone used deep learning, like an LSTM, for this? Answer: yes, some recent papers forecast LLM load with LSTMs, but over coarse windows of minutes to half an hour; work on BurstGPT-like traffic reports bursts that grow five times within two seconds, which is why we forecast a percentile with a fast tree model and keep a floor at the load now. We also tried one ourselves, on the same data: it was 4 percent less accurate than our trees and four times slower (slide 9).");
  table(s, [
    ["Work", "What it does", "What it misses"],
    ["Kubernetes HPA, KEDA [15, 16]", "Scale on the load now", "Late by the startup time"],
    ["Roy et al., CloudScale (2011) [2, 3]", "Forecast load, pad by hand", "One number, fixed margin"],
    ["Autopilot, Google (2020) [5]", "Learn limits from past usage", "Hours, not minute-long bursts"],
    ["Serverless in the Wild (2020) [6]", "Pre-warm by learned idle times", "Small functions, not LLMs"],
    ["MArk (2019) [7]", "Scale on a request-rate forecast", "Ignores request length"],
    ["ServerlessLLM (2024) [10]", "Load models 10–200× faster", "Shortens startup, still reacts"],
    ["Llumnix (2024) [11]", "Move requests between servers", "No forecast"],
  ], M, TOP, CW, [4.4, 4.0, CW - 8.4], 18, "left");
}

// ================================================================ 4 how ours differs
{
  const s = slide(false, "How our approach is different",
    "References as on the previous slide",
    "How our project differs, gap by gap. One: the tools react to the load now, and a server needs about a minute to start; we forecast the busiest moment of the next 60 seconds and order servers now, so they are ready when the surge arrives. Two: earlier forecasting autoscalers give one number and pad it by hand; we forecast a chosen percentile, called a quantile, so one setting chooses between cheaper and safer. Three: counting requests ignores that a long question loads a server much more than a short one; we add question and answer lengths. Four: few papers compare against Kubernetes' own tools, tuned fairly, on real LLM traffic; we run every autoscaler across all its settings and compare the cost at the same speed, on real recorded chatbot traffic.\n\nLikely question: what is new, if forecasting autoscalers existed in 2011? Answer: the combination for LLM serving: forecasting one startup time ahead, a quantile as the safety dial, request lengths as inputs, and a fair equal-speed comparison with HPA and KEDA.");
  const xl = M, wl = 5.3, xr = M + wl + 0.85, wr = W - M - xr, y0 = 2.05, h = 1.0, g = 0.18;
  s.addText("Earlier work", { x: xl, y: 1.55, w: wl, h: 0.4, fontSize: 16, bold: true, color: C.text2, margin: 0, isTextBox: true });
  s.addText("Our project", { x: xr, y: 1.55, w: wr, h: 0.4, fontSize: 16, bold: true, color: C.accent2, margin: 0, isTextBox: true });
  const rows = [
    ["Reacts to the load now; a server needs ~1 min [15, 16]", "Forecast the next 60 s, order servers now"],
    ["One-number forecast, margin set by hand [2, 3]", "Forecast a percentile: one cost–speed dial"],
    ["Counts requests, ignores their length [7, 11]", "Add question and answer lengths"],
    ["Rarely tested against tuned HPA and KEDA", "Every autoscaler at all settings, equal speed"],
  ];
  rows.forEach((r, i) => {
    const y = y0 + i * (h + g);
    box(s, xl, y, wl, h, r[0], null, "base", 18);
    box(s, xr, y, wr, h, r[1], null, "ours", 18);
    arrow(s, xl + wl + 0.08, y + h / 2, xr - 0.08, y + h / 2, { color: C.accent2 });
  });
}

// ================================================================ 5–7 architecture, control loop, forecaster (as in build_review.js)
section = "Architecture and implementation";
pres.addSection({ title: section });
{
  const s = slide(false, "System architecture",
    "Orange: what we built · blue: Kubernetes · dashed: the KEDA baseline (only one of the two scales at a time)",
    "The architecture, as it runs on the laptop. Inside the blue frame is a Kubernetes cluster made with kind, which runs Kubernetes inside Docker containers. The model servers are a Deployment, which is Kubernetes' way of saying keep N identical copies running, up to 4 here. Each copy, a pod, is a llama.cpp server running a small language model, Qwen 2.5 with half a billion parameters. A Service gives all copies one address and spreads requests across them.\n\nTraffic comes from our load generator, which replays real recorded chatbot traffic, BurstGPT, at the recorded times. In production this would be an API gateway. It counts requests going in and out, arrivals and completions, and their prompt and answer tokens. Every five seconds our controller reads those counters, the forecaster predicts the peak load of the next 60 seconds, and the controller sets replicas to the larger of the forecast and the load now, divided by 3, rounded up. It applies that with kubectl scale, which sets the same replica count Kubernetes' own autoscaler would set.\n\nThe dashed path is the baseline: Prometheus reads the servers' metrics every 5 seconds, and KEDA scales on the number of requests running and waiting. Only one of the two scales at a time.\n\nThe same controller code also drives the simulator used for the cost benchmark.\n\nLikely question: why not plug into the HPA? Answer: we set the same replica count field the HPA sets; the controller is separate so it can run the same code in the simulator.");
  // Kubernetes frame
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: 3.35, y: TOP, w: 9.38, h: 2.95, rectRadius: 0.06, fill: { color: C.background1 },
    line: { color: C.accent1, width: 1.25, dashType: "dash" }, objectName: "cluster frame" });
  label(s, "Kubernetes cluster (kind)", 3.55, 3.7, 2.4, { align: "left", color: C.accent1, h: 0.8 });
  // row 1: traffic → service → deployment
  box(s, M, 2.1, 2.45, 1.2, "Load generator", "real traffic", "ours");
  box(s, 3.6, 2.1, 2.2, 1.2, "Service", "one address", "k8s");
  arrow(s, M + 2.45 + 0.05, 2.7, 3.55, 2.7);
  // deployment with pods
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: 6.25, y: 1.9, w: 3.1, h: 2.6, rectRadius: 0.06, fill: { color: C.background2 },
    line: { color: C.accent1, width: 1.25 }, objectName: "deployment" });
  s.addText("Model servers", { x: 6.35, y: 1.95, w: 2.9, h: 0.4, fontSize: 18, bold: true, color: C.accent1, align: "center", margin: 0, isTextBox: true });
  ["pod: llama.cpp", "pod: llama.cpp", "… up to 4 pods"].forEach((t, i) =>
    box(s, 6.45, 2.4 + i * 0.68, 2.7, 0.58, t, null, null, 16));
  arrow(s, 5.85, 2.7, 6.2, 2.7);
  // prometheus + keda (baseline)
  box(s, 9.85, 1.95, 2.7, 1.0, "Prometheus", null, "base");
  box(s, 9.85, 3.35, 2.7, 1.0, "KEDA (baseline)", null, "base");
  arrow(s, 9.4, 2.45, 9.8, 2.45, { dash: true });
  arrow(s, 11.2, 2.95, 11.2, 3.3, { dash: true });
  arrow(s, 9.8, 3.85, 9.4, 3.85, { dash: true });
  // row 2: counters → forecaster → controller → scale
  const y2 = 5.15, h2 = 1.3;
  box(s, M, y2, 2.45, h2, "Request counters", null, "ours");
  box(s, 3.6, y2, 2.6, h2, "Forecaster", "peak of next 60 s", "ours");
  box(s, 6.6, y2, 2.75, h2, "Controller", "⌈max(forecast, now) ÷ 3⌉", "ours");
  arrow(s, M + 1.22, 3.35, M + 1.22, y2 - 0.05, { color: C.accent2 });
  arrow(s, M + 2.5, y2 + h2 / 2, 3.55, y2 + h2 / 2, { color: C.accent2 });
  arrow(s, 6.25, y2 + h2 / 2, 6.55, y2 + h2 / 2, { color: C.accent2 });
  arrow(s, 7.8, y2 - 0.05, 7.8, 4.55, { color: C.accent2 });
  label(s, "every 5 s", M + 1.35, 4.0, 1.35, { align: "left", color: C.accent2 });
  label(s, "kubectl scale", 7.95, 4.75, 2.0, { align: "left", color: C.accent2 });
  para(s, [{ text: "The same code drives the simulator.", options: { italic: true } }], 9.75, y2 + 0.15, 2.98, 1.1, 18);
}

// ================================================================ 7 control loop flow
{
  const s = slide(false, "How the controller decides, every 5 seconds",
    "Target per replica = 3 requests in the system at once, the same setting KEDA uses",
    "The control loop. Every five seconds: read the request counters; turn them into features, the arrival rate over windows from 5 seconds up to 15 minutes, and the request lengths; ask the forecaster for the busiest moment of the next sixty seconds, using its 90 percent safe forecast; compute replicas as the larger of the forecast and the load now, divided by three requests per server, rounded up; then apply it. Adding servers happens at once. Removing waits until no forecast of the past 60 seconds needed them, and a removed server finishes its running requests first. Wait 5 seconds, then again.\n\nThe target of 3 requests per server is the same setting KEDA uses, so forecast and KEDA are compared in the same unit.\n\nThe example at the bottom: 4 requests in the system now, and the forecast says up to 7 in the next minute. max(7, 4) = 7; 7 divided by 3 is 2.33; round up to 3 servers. The third server is ordered now, so it has finished starting when the 7 requests arrive.\n\nLikely question: why three requests per server? Answer: it is the same target we give KEDA, so the comparison is fair; each policy is also tested across a range of settings.");
  const steps = [
    ["1. Read", "the counters"],
    ["2. Features", "rate and lengths"],
    ["3. Forecast", "next 60 s peak"],
    ["4. Compute", "⌈max(f, now) ÷ 3⌉"],
    ["5. Apply", "add now, remove after 60 s"],
  ];
  const gap = 0.45, w = (CW - 4 * gap) / 5, y = TOP + 0.1, h = 1.8;
  steps.forEach((st, i) => {
    const x = M + i * (w + gap);
    box(s, x, y, w, h, st[0], st[1], i === 2 ? "dark" : "ours", 20);
    if (i < 4) arrow(s, x + w + 0.05, y + h / 2, x + w + gap - 0.05, y + h / 2, { color: C.accent2 });
  });
  // loop back: down from step 5, left along the bottom, up into step 1
  const ly = y + h + 0.5, x5 = M + 4 * (w + gap) + w / 2, x1 = M + w / 2;
  arrow(s, x5, y + h + 0.05, x5, ly, { color: C.accent2, noHead: true });
  arrow(s, x5, ly, x1, ly, { color: C.accent2, noHead: true });
  arrow(s, x1, ly, x1, y + h + 0.05, { color: C.accent2 });
  label(s, "every 5 s", (x1 + x5) / 2 - 1.5, ly - 0.4, 3.0, { color: C.accent2 });
  card(s, M, 4.75, CW, 1.8, { kicker: "EXAMPLE",
    head: "4 requests now; forecast says up to 7",
    body: "max(7, 4) = 7 → 7 ÷ 3 → round up → 3 servers, ordered now" });
}

// ================================================================ 8 forecaster: how
{
  const s = slide(false, "The forecaster: what goes in, what comes out",
    "Trained on days 0–39 · settings checked on days 40–46 · tested on days 47–60, which it never saw",
    "How the forecaster works. Inputs on the left: request rate, meaning arrivals per second measured over seven windows from five seconds to fifteen minutes, plus how many requests are in the system now and their recent maximum. And sequence length: how many tokens the incoming prompts have, and the lengths of answers that just finished. Lengths matter because ten long questions load a server much more than ten short ones. We only use answers that have finished, because a running answer's length is not known yet.\n\nThe model in the middle is gradient-boosted decision trees: many small yes/no decision trees, each correcting the ones before. We use scikit-learn's HistGradientBoostingRegressor. Instead of one best guess it is trained for a quantile, with quantile loss: the 90 percent model learns to be high enough 90 percent of the time. That percentage is the dial between cost and speed.\n\nThe output is the busiest moment of the next 60 seconds, in requests in the system, the unit KEDA scales on. A forecast takes about 0.1 milliseconds, far below the 5 second period.\n\nBottom right: the final model is trained on the inputs the controller really sees while it runs, including queues. Our first version was trained on an idealised history; slide 10 shows why that was a mistake and what fixing it gained.\n\nLikely question: what is a quantile? Answer: the 90 percent quantile is a value the true number stays below 90 percent of the time. Being too low makes users wait, too high costs servers; the quantile chooses the balance.");
  const y = TOP + 0.1, h = 2.15;
  card(s, M, y, 3.9, h, { kicker: "IN: REQUEST RATE", head: "Arrivals per second", body: "7 windows, 5 s to 15 min", kickerColor: C.accent1 });
  card(s, M, y + h + 0.25, 3.9, h, { kicker: "IN: SEQUENCE LENGTH", head: "Prompt and answer tokens", body: "lengths of recent requests", kickerColor: C.accent1 });
  box(s, 5.05, y + 1.0, 3.3, 2.55, "Gradient-boosted trees", "trained to be high enough 90% of the time", "dark", 20);
  card(s, 9.2, y, W - M - 9.2, h, { kicker: "OUT", head: "Busiest moment of the next 60 s", kickerColor: C.accent2 });
  card(s, 9.2, y + h + 0.25, W - M - 9.2, h, { kicker: "TRAINED ON", head: "What the controller sees live", body: "recorded inputs (slide 10)", kickerColor: C.accent2 });
  arrow(s, M + 3.95, y + 1.1, 5.0, y + 1.9);
  arrow(s, M + 3.95, y + h + 1.35, 5.0, y + 2.7);
  arrow(s, 8.4, y + 2.25, 9.15, y + 1.1, { color: C.accent2 });
}

// ================================================================ 8 how we test it
{
  const s = slide(false, "Implementation: how we test it",
    "SIMULATED: cost benchmark, startup and later-traffic tests · MEASURED: server speed, autoscaler timings, live cluster runs",
    "How we test it, row by row. Data: BurstGPT, 61 days of real requests to an Azure OpenAI chatbot service. The forecaster is trained on days 0 to 39, its settings are chosen on days 40 to 46, and everything is tested on days 47 to 60, which it never saw: 316,224 requests.\n\nThe simulator: a laptop cannot show savings, because all its servers share one CPU. So we wrote a discrete-event simulator, a program that replays every recorded request against simulated servers. Their speed is the speed we measured on the real llama.cpp server, including how they slow down when several requests share them. The only assumption is the 50 second GPU startup; we also tested 10 and 120 seconds. The same controller code runs in the simulator and on the cluster.\n\nIn time, the SLO or service level objective: the first word must appear within five times what it takes on an idle server, and each next word within a tenth of a second. Cost: server-hours, one server running for one hour, counting starting and stopping time.\n\nFair comparison: every autoscaler, including a fixed fleet, CPU HPA, KEDA with five different scale-down waits, a smoothed-average baseline, and a simple no-ML rule inside our own controller, is run across its whole range of settings, and we read the cost each needs to answer 97, 98 and 99 percent of requests in time. Any autoscaler can be cheaper by being slower, so cost at equal speed is the only fair way.\n\nLive: the same controller ran on the kind cluster against KEDA with replayed traffic.\n\nLikely question: why trust a simulator? Answer: its server speed and autoscaler timings are measured, the traffic is real, and the one assumption, the startup time, was varied.");
  table(s, [
    ["Part", "What we do"],
    ["Data", "BurstGPT, 61 days: train 0–39 · tune 40–46 · test 47–60 (316,224 requests)"],
    ["Simulator", "Replays every request; server speed measured; 50 s startup assumed"],
    ["In time (SLO)", "First word ≤ 5× idle time; each next word ≤ 0.1 s"],
    ["Cost", "Server-hours: one server for one hour"],
    ["Fair comparison", "Every autoscaler across its settings; cost at 97 / 98 / 99% in time"],
    ["Live check", "Same controller on the kind cluster, against KEDA"],
    ["Stack", "Python, scikit-learn, PyTorch · Docker, kind, Helm · llama.cpp · Prometheus, KEDA"],
  ], M, TOP, CW, [2.9, CW - 2.9], 18);
}

// ================================================================ 9 choosing the forecaster: simple rules, linear, MLP, LSTM, trees
{
  const s = slide(false, "Choosing the forecaster: simple rules, linear, MLP, LSTM, trees",
    "Forecast error: quantile 0.9, unseen days 47–60 · server-hours: SIMULATED, inside our controller, 98% in time · * trained on live inputs (slide 10)",
    "Before settling on a model we tried the alternatives on exactly the same job: the same target, the busiest moment of the next 60 seconds; the same 90 percent quantile loss; the same training days; scored on the same unseen days.\n\nRead the table top to bottom. No model, next minute equals now, is high enough only 13 percent of the time. A simple rule with no machine learning, the highest load of the last two minutes plus a fixed margin, is already good: error 0.225. A linear model is worse. The LSTM, a deep-learning model that reads the raw 15-minute history, is 0.219. The MLP, a small neural network, and our trees tie: 0.212 and 0.211.\n\nThe last column is what really counts: server-hours when the forecaster drives our controller, for 98 percent in time. The MLP and trees tie there too, 654 against 656. The simple rule needs 711, 8 percent more.\n\nWhy is the LSTM not better? It gets only raw 5-second readings and must learn by itself what the other models are handed: rates over 15 minutes, averages, request lengths. It was small and trained only 8 rounds, and it is 4 times slower. More importantly, the remaining error is sudden bursts that no history shows: at the start of a surge every model's 90 percent forecast was high enough only about 60 percent of the time. A bigger model cannot see what is not in the data.\n\nWhy not the MLP, if it ties? It would work. In the controller it ties at 97 and 98 percent and is worse at 99 percent, 912 against 850 server-hours. We kept trees because they handle missing values, need no scaling, and cannot predict outside the range seen in training.\n\nLikely question: did you tune the deep models as much as the trees? Answer: no, each got a reasonable default and early stopping; we claim only that on this data they did not beat the trees.");
  const b = (t) => ({ text: t, bold: true });
  table(s, [
    ["Forecaster", "Error", "High enough", "Server-hours"],
    ["No model: next minute = now", "1.402", "12.7%", "–"],
    ["Simple rule: max of last 2 min + margin", "0.225", "92.8%", "711"],
    ["Linear", "0.344", "86.1%", "–"],
    ["LSTM (deep learning, raw history)", "0.219", "91.8%", "–"],
    ["MLP (neural network, 2 × 64)", "0.212", "90.5%", "654*"],
    [b("Gradient-boosted trees (ours)"), b("0.211"), b("91.5%"), b("656*")],
  ], M, TOP, CW, [CW - 6.6, 1.6, 2.2, 2.8], 20);
  para(s, [{ text: "MLP = trees, LSTM a little worse, the no-ML rule close behind. What’s left is bursts no model can see.", options: { bold: true, color: C.text1 } }], M, 5.75, CW, 0.9, 20);
}

// ================================================================ 10 the flaw we found and fixed
section = "Results and interpretation";
pres.addSection({ title: section });
{
  const s = slide(false, "Result 1: we found a flaw in our own training, and fixed it",
    "SIMULATED · train/serve skew: inputs at training time differed from inputs at run time · server-hours at 97 / 98 / 99% in time",
    "Our first result is a mistake we found in our own method, and its fix.\n\nThe first version was trained on an ideal history: every request served at once, no waiting. But when the controller runs, there are moments with too few servers, and requests queue. Queued requests count as requests in the system, so the load looks higher: on average 34 percent higher, and its two-minute maximum 50 percent higher. The model had never seen a queue, so it read a queue as a surge coming. During queueing, it forecast 28.5 requests when the true peak was 8.75, three times too high, and ordered far too many servers.\n\nThis is a known problem in machine learning, called train/serve skew: the inputs at training time differ from the inputs when the model is used.\n\nThe fix: run our controller in the simulator on the training days only, record exactly what it sees, and retrain on that. The test days stay unseen. Result: 5 to 7 percent fewer server-hours at the same speed, and the same improvement with a different random seed.\n\nThe lesson, which we think is our most general finding: a controller's model must be trained on what the controller will see when it runs, not on an idealised history.\n\nLikely question: is this cheating, training on the simulator? Answer: no, only the training days are replayed; the test days are never used for training.");
  const steps = [
    { kicker: "TRAINED ON", head: "Ideal history", body: "every request served at once" },
    { kicker: "LIVE", head: "Requests queue", body: "load looks 34–50% higher" },
    { kicker: "SO THE MODEL", head: "Saw a surge", body: "forecast 28.5, true peak 8.75", dark: true },
  ];
  const gap = 0.45, w = (CW - 2 * gap) / 3, y = TOP, h = 1.75;
  steps.forEach((st, i) => {
    card(s, M + i * (w + gap), y, w, h, { ...st, headSize: 22, kickerColor: C.accent2 });
    if (i < 2) arrow(s, M + i * (w + gap) + w + 0.05, y + h / 2, M + (i + 1) * (w + gap) - 0.05, y + h / 2, { color: C.accent2 });
  });
  const y2 = 4.0, wl = 5.6;
  card(s, M, y2, wl, 2.2, { kicker: "FIX", head: "Train on what the controller sees", body: "replay our controller on the training days, record its inputs, retrain", headSize: 22, kickerColor: C.accent1 });
  const b = (t) => ({ text: t, bold: true });
  table(s, [
    ["Server-hours", "97%", "98%", "99%"],
    ["First version", "615", "693", "914"],
    [b("Trained on live inputs"), b("587"), b("656"), b("850")],
    ["Fewer", "5%", "5%", "7%"],
  ], M + wl + 0.5, y2, CW - wl - 0.5, [CW - wl - 0.5 - 3.3, 1.1, 1.1, 1.1], 20);
}

// ================================================================ 11 cost result
{
  const s = slide(false, "Result 2: same speed, about 20% fewer server-hours than KEDA",
    "SIMULATED · 316,224 requests, unseen days 47–60 · server speed measured, 50 s startup assumed",
    "The main result. The chart has cost going up and slow requests going right, so lower-left is better; each line is one autoscaler across all its settings. Ours, in orange, is below every reactive one.\n\nThe table reads the cost at equal speed, in server-hours over 14 days. KEDA with its default 5-minute wait needs 757, 807 and 1102 to answer 97, 98 and 99 percent of requests in time. We also tuned KEDA's wait, from 60 to 600 seconds, and took its best at each level: 730, 807, 1091. Ours needs 587, 656 and 850: 22, 19 and 23 percent fewer than default KEDA, and 20, 19 and 22 percent fewer than the best-tuned KEDA.\n\nThe row in between is honest and important: the simple no-ML rule inside our controller already needs only 655, 711 and 802. So the controller design does most of the work; the trained model adds 8 to 10 percent at 97 and 98 percent, and at 99 percent the simple rule is actually cheaper. The next slide but two explains why.\n\nAny autoscaler beats a fixed fleet by two to four times. The oracle, our controller with a perfect forecast, needs about 465, so there is room left, which is the unpredictable bursts.\n\nLikely question: is the saving real or simulated? Answer: simulated, with measured server speed and real traffic; the laptop cannot show it because its servers share one CPU.");
  const b = (t) => ({ text: t, bold: true });
  table(s, [
    ["In time", "97%", "98%", "99%"],
    ["Fixed fleet", "1739", "2738", "3622"],
    ["CPU HPA", "718", "879", "1157"],
    ["KEDA (default)", "757", "807", "1102"],
    ["KEDA, best wait", "730", "807", "1091"],
    ["Simple rule, no ML", "655", "711", "802"],
    [b("Ours"), b("587"), b("656"), b("850")],
    ["Oracle (perfect)", "461", "463", "465"],
  ], M, TOP, 5.6, [2.45, 1.05, 1.05, 1.05], 18);
  para(s, [{ text: "vs KEDA: 22 / 19 / 23% fewer", options: { bold: true, color: C.text1, breakLine: true } }, { text: "vs KEDA at its best wait: 20 / 19 / 22% fewer", options: { bold: true, color: C.text1 } }], M, 5.45, 5.6, 0.9, 18);
  chart(s, "frontier_v2.png", "Line chart of cost in server-hours against the share of requests answered too slowly, one curve per autoscaler. Ours lies below KEDA and CPU HPA; the simple no-ML rule is close to ours; the oracle is far lower, near 465 server-hours", 6.4, TOP, 6.33);
}

// ================================================================ 12 real cluster
{
  const s = slide(false, "Result 3: it runs on real Kubernetes",
    "MEASURED on the laptop cluster, with the first version of the model",
    "Real Kubernetes, measured. In a three-minute live run our controller scaled the real cluster from one to three servers and back; all 37 requests completed and 36 were in time. In a longer comparison with KEDA, two runs each: 77 percent answered in time for KEDA and 79 percent for ours; average servers 1.72 for KEDA and 1.99 for ours; the second server was ready after 136 seconds with KEDA and 87 seconds with ours, 49 seconds earlier.\n\nIt did not save on the laptop: 16 percent more servers for about the same speed, because laptop servers share one CPU, so extra servers add little. So the laptop proves the controller works on Kubernetes; the size of the saving comes from the simulation. These runs used the first version of the model.\n\nLikely question: why not run it on the cloud? Answer: our test is 14 days of traffic for over 100 settings; on real GPUs that is months of GPU time. Autoscaling research usually measures real servers and then simulates; the next step is calibrating the simulator on one cloud GPU for a few hours.");
  const half = (CW - 0.5) / 2, x2 = M + half + 0.5;
  s.addText("Live demo, 3 minutes", { x: M, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["", "Result"], ["Requests completed", "37 of 37"], ["Answered in time", "36 of 37"], ["Servers", "1 → 3 → down"]],
        M, TOP + 0.6, half, [half - 2.4, 2.4], 20);
  s.addText("Vs KEDA, 2 runs each", { x: x2, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["", "KEDA", "Ours"], ["In time", "77%", "79%"], ["Average servers", "1.72", "1.99"], ["2nd server ready", "136 s", "87 s"]],
        x2, TOP + 0.6, half, [half - 2.6, 1.3, 1.3], 20);
  para(s, [{ text: "Laptop servers share one CPU: it works here; the saving shows in simulation." }], M, 5.0, CW, 0.9, 20);
}

// ================================================================ 13 robustness
{
  const s = slide(false, "Result 4: holds with other seeds, new traffic, slower starts",
    ROBUST.footer,
    ROBUST.notes);
  const half = (CW - 0.5) / 2, x2 = M + half + 0.5;
  s.addText("Final model: fewer than KEDA", { x: M, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, ROBUST.rows, M, TOP + 0.6, half, [half - 3.3, 1.1, 1.1, 1.1], 20);
  s.addText("If a server starts slower…", { x: x2, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["Startup time", "Fewer than KEDA"], ["10 s", "9%"], ["50 s (main runs)", "19%"], [{ text: "120 s", bold: true }, { text: "28%", bold: true }]],
        x2, TOP + 0.6, half, [half - 2.6, 2.6], 20);
  para(s, [{ text: ROBUST.takeaway, options: { bold: true, color: C.text1 } }], M, 5.35, CW, 0.9, 20);
}

// ================================================================ 14 interpretation
{
  const s = slide(false, "What the results mean",
    "SIMULATED · simple rule = highest load of the last 2 min + a margin, inside our controller · oracle = perfect forecast",
    "Interpretation, in four points, and we tested each instead of guessing.\n\nOne: the controller design does most of the work. Forecasting a minute ahead, never going below the load now, and removing servers after 60 seconds instead of 300: even with a simple rule and no machine learning, that is 12 to 27 percent cheaper than KEDA. And with KEDA's own 300 second wait, our model still saves 10 to 24 percent, so the forecast itself matters too, not only the shorter wait.\n\nTwo: what machine learning adds. 8 to 10 percent more at 97 and 98 percent in time. At 99 percent it does not: the simple rule needs 802, ours 850. To be 99 percent safe you must survive the rare sudden bursts, and the model's forecast there is no better than a fixed margin. But on traffic six weeks later the model beat the simple rule at every level, by 6 to 13 percent, so its value is not zero at 99 percent; it depends on the traffic.\n\nThree: the limit is information, not the model. At the start of a surge the 90 percent forecast was high enough only about 60 percent of the time, with trees, MLP, LSTM, and even with time-of-day and yesterday's load as extra inputs. A perfect forecast would need about 465 server-hours. Closing that gap needs new signals, for example users starting sessions, not a bigger model.\n\nFour: train the model on what the controller sees. That fix alone saved 5 to 7 percent. And prediction pays more as servers start slower: 9, 19, 28 percent.\n\nLikely question: so do you even need machine learning? Answer: you need the predictive controller; a simple rule gets most of the saving. The model adds 8 to 10 percent at the speed targets most services use, at almost no cost, about 0.1 ms per forecast.");
  const items = [
    { kicker: "THE CONTROLLER DOES MOST", head: "No-ML rule: 12–27% below KEDA", body: "forecast a minute ahead, floor at now, remove after 60 s" },
    { kicker: "WHAT ML ADDS", head: "8–10% more at 97–98%", body: "not at 99% on test days; on later traffic 6–13% at every level" },
    { kicker: "THE LIMIT", head: "Sudden bursts", body: "high enough only ~60% at surge starts; perfect forecast ~465 h" },
    { kicker: "THE LESSON", head: "Train on what the controller sees", body: "fixing that saved 5–7%; slower starts → bigger savings" },
  ];
  const gap = 0.3, w = (CW - gap) / 2, h = 2.3;
  items.forEach((it, i) => card(s, M + (i % 2) * (w + gap), TOP + Math.floor(i / 2) * (h + gap), w, h, { ...it, headSize: 24, bodySize: 18, kickerColor: C.accent2 }));
}

// ================================================================ 15 conclusion
{
  const s = slide(true, "Conclusion: forecasting the next minute saves servers",
    "Project D12 · code, results and every experiment in the project repository · every number reruns from config.yaml",
    "To close. What we achieved: a predictive controller that runs unchanged in the simulator and on real Kubernetes, where it started and removed real servers; about 20 percent fewer server-hours than KEDA at the same speed in simulation, even against KEDA's best-tuned setting, and the same with other random seeds; a fair test against tuned KEDA, a no-ML rule, an MLP and an LSTM; and a flaw in our own training, train/serve skew, found and fixed.\n\nLimits, said plainly: the title mentions vision models, but we built and tested only a language model service. The savings are simulated, and the server speed in the simulator was measured on a CPU server, not a GPU; the comparison is fair because every autoscaler runs on the same simulated servers, but the absolute numbers need a GPU to confirm. At 99 percent a simple rule matches the model, and sudden bursts stay unpredictable. The model must be retrained as traffic changes.\n\nNext steps: calibrate the simulator on one cloud GPU, test an image model, retrain automatically, and look for signals that announce bursts.\n\nLikely question: can you show it running? Answer: yes, uv run python -m autoscaler demo runs it on the real cluster for three minutes.");
  const col = (CW - 0.6) / 2, x2 = M + col + 0.6;
  s.addText("Achieved", { x: M, y: 1.75, w: col, h: 0.45, fontSize: 20, bold: true, color: C.accent3, margin: 0, isTextBox: true });
  s.addText("Limits and next steps", { x: x2, y: 1.75, w: col, h: 0.45, fontSize: 20, bold: true, color: C.accent3, margin: 0, isTextBox: true });
  const done = ["Controller runs in simulator and on Kubernetes", "About 20% fewer server-hours than KEDA (simulated)",
                "Fair test: tuned KEDA, no-ML rule, MLP, LSTM", "Found and fixed a train/serve flaw: 5–7% saved"];
  const limits = ["Language model only; vision not tested", "Simulated; next, calibrate on a real GPU",
                  "At 99%, a simple rule can match the model", "Bursts stay unpredictable; retrain as traffic changes"];
  const list = (items, x, mark) => s.addText(items.map((t, i) => ({ text: t, options: { bullet: { code: mark }, breakLine: i < items.length - 1 } })),
    { x, y: 2.35, w: col, h: 4.2, fontSize: 20, color: C.background1, valign: "top", margin: 0, paraSpaceAfter: 14, isTextBox: true });
  list(done, M, "2713");
  list(limits, x2, "2022");
}

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("written " + OUT);
})();
