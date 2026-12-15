// Builds the final presentation deck (at most 15 slides, as the HoD asked): problem statement, state of the art,
// how our approach differs, architecture, implementation, results, interpretation of results.
// Same look and helpers as build_review.js. Sized for projection: body text 16 pt or more; detail in speaker notes.
// Usage (from this folder):  PPTX_SKILL=<pptx skill folder> node build_final.js
// Output: ../docs/D12-Final-Presentation.pptx. Charts come from ../docs/figures.
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const FIG = path.resolve(__dirname, "../docs/figures");
const OUT = path.resolve(__dirname, "../docs/D12-Final-Presentation.pptx");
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
  s.addText("Forecast the next minute of traffic, start servers before the rush: 14–19% fewer server-hours than KEDA at the same speed (simulated)",
            { x: M, y: 4.05, w: CW, h: 0.95, fontSize: 20, color: C.accent4, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "Team", options: { bold: true, color: C.accent3, breakLine: true } },
             { text: "Mohammed Mujtabaa (100523733071) · Nanditha Azmera (100523729055) · Mohammed Saad (100523733069)", options: { color: C.background1 } }],
            { x: M, y: 5.1, w: CW, h: 0.9, fontSize: 16, margin: 0, valign: "top", paraSpaceAfter: 4, isTextBox: true });
  s.addText("Centre of Excellence in Artificial Intelligence and Machine Learning, University College of Engineering, Osmania University (UCEOU)", { placeholder: "body" });
  s.addNotes("Introduce the team and the project in one sentence: we built an autoscaler that predicts how busy an AI chatbot service will be in the next minute and starts servers before the rush, instead of after it. Then say the headline result on the slide: at the same answer speed it needs 14 to 19 percent fewer server-hours than KEDA, Kubernetes' standard request-based autoscaler, in simulation on 14 days of real traffic.\n\nThe talk follows seven parts: the problem, what others have done, how ours is different, the architecture, how we built it, the results, and what the results mean.\n\nLikely question: what does autoscaling mean? Answer: automatically changing how many copies of a server are running, so there are enough when traffic is high and few when it is low.");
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
    "How the forecaster works. Inputs on the left: request rate, meaning arrivals per second measured over seven windows from five seconds to fifteen minutes, plus how many requests are in the system now and their recent maximum. And sequence length: how many tokens the incoming prompts have, and the lengths of answers that just finished. Lengths matter because ten long questions load a server much more than ten short ones. We only use answers that have finished, because a running answer's length is not known yet.\n\nThe model in the middle is gradient-boosted decision trees: many small yes/no decision trees, each correcting the ones before. We use scikit-learn's HistGradientBoostingRegressor. Instead of one best guess it is trained for a quantile, with quantile loss: the 90 percent model learns to be high enough 90 percent of the time. That percentage is the dial between cost and speed.\n\nThe output is the busiest moment of the next 60 seconds, in requests in the system, the unit KEDA scales on. A forecast takes 0.13 milliseconds, fast enough to run every 5 seconds.\n\nLikely question: what is a quantile? Answer: the 90 percent quantile is a value the true number stays below 90 percent of the time. Being too low makes users wait, too high costs servers; the quantile chooses the balance.");
  const y = TOP + 0.1, h = 2.15;
  card(s, M, y, 3.9, h, { kicker: "IN: REQUEST RATE", head: "Arrivals per second", body: "7 windows, 5 s to 15 min", kickerColor: C.accent1 });
  card(s, M, y + h + 0.25, 3.9, h, { kicker: "IN: SEQUENCE LENGTH", head: "Prompt and answer tokens", body: "lengths of recent requests", kickerColor: C.accent1 });
  box(s, 5.05, y + 1.0, 3.3, 2.55, "Gradient-boosted trees", "trained to be high enough 90% of the time", "dark", 20);
  card(s, 9.2, y, W - M - 9.2, h, { kicker: "OUT", head: "Busiest moment of the next 60 s", kickerColor: C.accent2 });
  card(s, 9.2, y + h + 0.25, W - M - 9.2, h, { kicker: "SPEED", head: "0.13 ms per forecast", body: "fast enough for every 5 s", kickerColor: C.accent2 });
  arrow(s, M + 3.95, y + 1.1, 5.0, y + 1.9);
  arrow(s, M + 3.95, y + h + 1.35, 5.0, y + 2.7);
  arrow(s, 8.4, y + 2.25, 9.15, y + 1.1, { color: C.accent2 });
}

// ================================================================ 8 how we test it
{
  const s = slide(false, "Implementation: how we test it",
    "SIMULATED: cost benchmark, startup and later-traffic tests · MEASURED: server speed, autoscaler timings, live cluster runs",
    "How we test it, row by row. Data: BurstGPT, 61 days of real requests to an Azure OpenAI chatbot service. The forecaster is trained on days 0 to 39, its settings are chosen on days 40 to 46, and everything is tested on days 47 to 60, which it never saw: 316,224 requests.\n\nThe simulator: a laptop cannot show savings, because all its servers share one CPU. So we wrote a discrete-event simulator, a program that replays every recorded request against simulated servers. Their speed is the speed we measured on the real llama.cpp server, including how they slow down when several requests share them. The only assumption is the 50 second GPU startup; we also tested 10 and 120 seconds. The same controller code runs in the simulator and on the cluster.\n\nIn time, the SLO or service level objective: the first word must appear within five times what it takes on an idle server, and each next word within a tenth of a second. Cost: server-hours, one server running for one hour, counting starting and stopping time.\n\nFair comparison: every autoscaler, including a fixed fleet, CPU HPA, KEDA and a smoothed-average baseline, is run across its whole range of settings, and we read the cost each needs to answer 97, 98 and 99 percent of requests in time. Any autoscaler can be cheaper by being slower, so cost at equal speed is the only fair way.\n\nLive: the same controller ran on the kind cluster against KEDA with replayed traffic.\n\nLikely question: why trust a simulator? Answer: its server speed and autoscaler timings are measured, the traffic is real, and the one assumption, the startup time, was varied.");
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

// ================================================================ 9 why this model: we tried others
{
  const s = slide(false, "Why gradient-boosted trees: we also tried deep learning",
    "Same target, loss (quantile 0.9), training days 0–39, tuning days 40–46 · scored on unseen days 47–60 · same laptop CPU",
    "Before settling on gradient-boosted trees, we trained other kinds of models on exactly the same job: the same target, the busiest moment of the next 60 seconds; the same quantile loss at 0.9; the same training days 0 to 39; days 40 to 46 to pick each network's best training round; and scored on the same unseen days 47 to 60, 167,312 busy moments.\n\nRead the table. No model at all, assuming the next minute equals now, has an error of 1.40 and is high enough only 13 percent of the time. A linear model, one weighted sum of the inputs, is clearly worse than ours: 0.344, 63 percent more error. A small neural network, an MLP with two layers of 64 units, ties with ours: 0.212 against 0.211. An LSTM, a recurrent deep-learning model that reads the raw 15-minute history itself without our hand-made features, is 4 percent worse, 0.219, and about four times slower per forecast.\n\nSo we kept the trees, for practical reasons, not accuracy or speed: the same accuracy as the best network; they handle missing values (a window with no requests yet) natively, where the networks needed them patched; they need no feature scaling; and they cannot predict outside the range seen in training, where the networks had to be capped. The MLP was actually faster in this run, 0.031 against 0.082 ms, but our trees run through a simple numpy loop we wrote, and both are thousands of times faster than the 5 second control period, so speed decides nothing here. We are not claiming deep learning cannot do better: the LSTM was still improving slightly at its last training round, and a bigger one might close the gap. Our claim is that on this data it did not beat the simpler model.\n\nThe speed column was measured in this run on the laptop; an earlier measurement of our trees gave 0.13 ms. Either way all of them are well under a millisecond, far below the 5 second control period.\n\nLikely question: the MLP is as accurate and faster, so why not use it? Answer: it would work too; the difference is too small to matter. We kept the trees because they handle missing inputs and stay within the training range without extra patches.\n\nThis is run by: uv run python -m autoscaler compare-models. Results in results/model_comparison.md.\n\nLikely question: why not a Transformer? Answer: we did not try one; the LSTM and MLP already match the trees, so a bigger model has little room to help on these signals.");
  const b = (t) => ({ text: t, bold: true });
  table(s, [
    ["Model", "Forecast error", "High enough", "ms per forecast"],
    ["No model: next minute = now", "1.402", "12.7%", "0"],
    ["Linear", "0.344", "86.1%", "0.010"],
    ["MLP (neural network, 2 × 64)", "0.212", "90.5%", "0.031"],
    ["LSTM (deep learning, raw 15-min history)", "0.219", "91.8%", "0.360"],
    [b("Gradient-boosted trees (ours)"), b("0.211"), b("91.5%"), b("0.082")],
  ], M, TOP, CW, [CW - 6.6, 2.2, 2.0, 2.4], 20);
  para(s, [{ text: "MLP ties ours; LSTM 4% worse; linear 63% worse. All far under 1 ms, so speed decides nothing.", options: { bold: true, color: C.text1 } }], M, 5.35, CW, 0.9, 20);
}

// ================================================================ 10 forecast accuracy (as in build_review.js)
section = "Results and interpretation";
pres.addSection({ title: section });
{
  const s = slide(false, "Result 1: the forecast can be trusted on days it never saw",
    "Computed on days 47–60 of the real recorded traffic, which the model never saw",
    "First result, the forecaster. We asked for a forecast that is high enough 90 percent of the time. On the 14 unseen days it was high enough 92 percent of the time, so its safety margin means what it says. Assuming the next minute will be like now, what KEDA effectively does, is high enough only 13 percent of the time. Adding question and answer lengths lowers the forecast error by 3 to 11 percent. The chart shows forecast error at different safety levels: our models in blue and orange are far below the no-forecast bar.\n\nLikely question: why is 92 not exactly 90? Answer: it is slightly cautious, which is the safe direction; the important thing is it is close to what we asked for on data it never saw.");
  s.addText([{ text: "92%", options: { fontSize: 48, bold: true, color: C.accent2, breakLine: true } },
             { text: "high enough (we asked for 90%)", options: { fontSize: 20, color: C.text2 } }],
            { x: M, y: TOP, w: 5.3, h: 1.6, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "13%", options: { fontSize: 48, bold: true, color: C.accent1, breakLine: true } },
             { text: "for “next minute = now”, as KEDA assumes", options: { fontSize: 20, color: C.text2 } }],
            { x: M, y: 3.5, w: 5.3, h: 1.6, margin: 0, valign: "top", isTextBox: true });
  para(s, [{ text: "Adding lengths cuts forecast error by 3–11%." }], M, 5.35, 5.3, 0.9, 20);
  chart(s, "forecast.png", "Bar chart of forecast error per quantile on the held-out days: assuming the load stays as now gives 0.8 to 1.5 requests; the forecasters give 0.33 falling to 0.06, with the sequence-length features slightly lower at every quantile", 6.3, TOP, 6.4);
}

// ================================================================ 11 cost result
{
  const s = slide(false, "Result 2: same speed, 14–19% fewer server-hours than KEDA",
    "SIMULATED · 316,224 requests, unseen days 47–60 · server speed measured, 50 s startup assumed",
    "The main result. The chart has cost going up and slow requests going right, so lower-left is better; each line is one autoscaler across its settings. Ours, in orange, is below every reactive one. Read at equal speed in the table, in server-hours over 14 days: to answer 98 percent in time, KEDA needs 807 server-hours, we need 693, 14 percent fewer; 19 percent fewer at 97 and 17 percent at 99. Any autoscaler beats a fixed fleet by two to four times. EWMA-UCB, a smoothed average with a safety margin that needs no training, is no better than KEDA, so the trained model matters. Our model with arrival counts only is already close; adding lengths saves 1 to 6 percent more. The perfect-forecast oracle needs about 465, so there is still room.\n\nLikely question: is the saving real or simulated? Answer: simulated, with measured server speed and real traffic. On the laptop cluster it cannot show, because servers share one CPU.");
  const b = (t) => ({ text: t, bold: true });
  table(s, [
    ["In time", "97%", "98%", "99%"],
    ["Fixed fleet", "1739", "2738", "3622"],
    ["CPU HPA", "718", "879", "1157"],
    ["KEDA", "757", "807", "1102"],
    ["EWMA-UCB", "732", "840", "1554"],
    ["Ours, counts only", "622", "702", "968"],
    [b("Ours"), b("615"), b("693"), b("914")],
    ["Oracle (perfect)", "461", "463", "465"],
  ], M, TOP, 5.6, [2.4, 1.05, 1.05, 1.1], 18);
  para(s, [{ text: "vs KEDA: 19%, 14%, 17% fewer. KEDA re-tuned (60–600 s wait): still 16 / 14 / 24% fewer.", options: { bold: true, color: C.text1 } }], M, 5.95, 5.6, 0.8, 16);
  chart(s, "frontier.png", "Line chart of cost in server-hours against the share of requests answered too slowly, one curve per autoscaler. Our controller's curve lies below KEDA, CPU HPA and EWMA-UCB at every level; the oracle's line is far lower, near 465 server-hours", 6.4, TOP, 6.33);
}

// ================================================================ 12 real cluster (as in build_review.js)
{
  const s = slide(false, "Result 3: it runs on real Kubernetes",
    "MEASURED on the laptop cluster",
    "Real Kubernetes, measured. In a three-minute live run our controller scaled the real cluster from one to three servers and back; all 37 requests completed and 36 were in time. In a longer comparison with KEDA, two runs each: 77 percent answered in time for KEDA and 79 percent for ours; average servers 1.72 for KEDA and 1.99 for ours; the second server was ready after 136 seconds with KEDA and 87 seconds with ours, so ours ordered it 49 seconds earlier. It did not save money on the laptop, 16 percent more servers for about the same speed, because laptop servers share one CPU, so extra servers add little. So the laptop proves the controller works; the size of the saving comes from the simulation.");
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
  const s = slide(false, "Result 4: holds for slower starts and 6 weeks later",
    "SIMULATED · server-hours for 97% in time (startup rows) or 97–99% (later traffic) · model not retrained on later traffic",
    "Two checks on whether the result depends on our assumptions. Left: the startup time, the one number we assumed. With a 10 second startup we save 9 percent against KEDA, at 50 seconds 19 percent, at 120 seconds 28 percent, all for 97 percent in time. The slower the start, the more it pays to know the future: that is the whole idea of the project, confirmed.\n\nRight: traffic the model never saw, from the same service, and the model was not retrained. Six weeks later the forecast was still high enough 90 percent of the time and we saved 11 to 15 percent. Seven months later the traffic had become much burstier: the forecast was high enough only 78 percent of the time and there was no saving. Retrained on that traffic it was reliable again, 92 percent. So in practice the model must be retrained regularly, for example weekly.\n\nLikely question: why did it fail seven months later? Answer: the traffic pattern changed; the model's error grew about six times. Every forecasting model needs retraining when traffic changes.");
  const half = (CW - 0.5) / 2, x2 = M + half + 0.5;
  s.addText("If a server starts slower…", { x: M, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["Startup time", "Fewer than KEDA"], ["10 s", "9%"], ["50 s (main runs)", "19%"], [{ text: "120 s", bold: true }, { text: "28%", bold: true }]],
        M, TOP + 0.6, half, [half - 2.6, 2.6], 20);
  s.addText("On traffic it never saw…", { x: x2, y: TOP, w: half, h: 0.45, fontSize: 22, bold: true, color: C.text1, margin: 0, isTextBox: true });
  table(s, [["Later traffic", "Fewer than KEDA"], ["6 weeks later", "11–15%"], ["7 months later", "none"], ["7 months, retrained", "forecast 92% again"]],
        x2, TOP + 0.6, half, [half - 2.9, 2.9], 20);
  para(s, [{ text: "Slower starts → prediction pays more. Traffic drifts → retrain regularly.", options: { bold: true, color: C.text1 } }], M, 5.2, CW, 0.8, 20);
}

// ================================================================ 14 interpretation
{
  const s = slide(false, "What the results mean",
    "SIMULATED · ours with KEDA’s 300 s wait: 682 / 720 / 834 server-hours vs KEDA 757 / 807 / 1102 (97 / 98 / 99% in time)",
    "Interpretation, in four points. One, where the saving comes from. We tested it instead of guessing. We gave our controller the same 300 second wait as KEDA before removing a server: it still needs 10, 11 and 24 percent fewer server-hours than KEDA at 97, 98 and 99 percent in time. So about half the saving is the forecast itself, servers ready before the surge, and the rest comes from being able to remove servers after 60 seconds. We also checked the other direction: KEDA with shorter or longer waits, 60, 120, 180 and 600 seconds. Its best setting at each level is still 16, 14 and 24 percent more expensive than ours. One honest detail: at 99 percent, our controller is cheapest with the long 300 second wait, 834 server-hours; our main setting of 60 seconds needs 914.\n\nTwo, prediction matters more as startup gets slower: 9, 19, 28 percent. Large models on GPUs start slowly, so this is where it counts.\n\nThree, there is room left: a perfect forecast needs about 465 server-hours, we need 615 to 914. The gap is bursts that start from nothing, which no model can see coming from load numbers alone.\n\nFour, the forecast is the cheap part: 0.13 ms per forecast, and most of its value is in the arrival rate; lengths add 1 to 6 percent.\n\nLikely question: so is it worth it? Answer: in simulation, 14 to 19 percent of GPU server-hours at the same speed, from a model that costs almost nothing to run; but it has to be retrained as traffic changes and confirmed on real GPUs.");
  const items = [
    { kicker: "WHERE THE SAVING COMES FROM", head: "Half forecast, half sooner removal", body: "with KEDA’s own 300 s wait, ours still needs 10–24% fewer" },
    { kicker: "WHEN IT MATTERS MOST", head: "Slow-starting models", body: "saving 9% → 19% → 28% as startup grows" },
    { kicker: "ROOM LEFT", head: "Perfect forecast: ~465 h", body: "ours 615–914 h; bursts from nothing stay unpredictable" },
    { kicker: "COST OF FORECASTING", head: "0.13 ms per forecast", body: "most signal is the arrival rate; lengths add 1–6%" },
  ];
  const gap = 0.3, w = (CW - gap) / 2, h = 2.3;
  items.forEach((it, i) => card(s, M + (i % 2) * (w + gap), TOP + Math.floor(i / 2) * (h + gap), w, h, { ...it, headSize: 24, bodySize: 18, kickerColor: C.accent2 }));
}

// ================================================================ 15 conclusion
{
  const s = slide(true, "Conclusion: predicting the next minute saves servers at the same speed",
    "Project D12 · code, results and report in the project repository · every number reruns from config.yaml",
    "To close. What we achieved: a predictive controller that runs unchanged in the simulator and on real Kubernetes, where it started and removed real servers; a forecaster from request rate and lengths whose 90 percent safe forecast was high enough 92 percent of the time on unseen days; a fair benchmark against HPA and KEDA; and 14 to 19 percent fewer server-hours than KEDA at the same speed, in simulation, 11 to 15 percent six weeks later.\n\nLimits, said plainly: the title mentions vision models, but we built and tested only a language model service; the savings are simulated because no GPU was available; on the laptop cluster it works but cannot save, because servers share one CPU; and the model must be retrained as traffic changes. Next steps: real GPU servers, an image model, and automatic retraining.\n\nLikely question: can you show it running? Answer: yes, uv run python -m autoscaler demo runs it on the real cluster for three minutes.");
  const col = (CW - 0.6) / 2, x2 = M + col + 0.6;
  s.addText("Achieved", { x: M, y: 1.75, w: col, h: 0.45, fontSize: 20, bold: true, color: C.accent3, margin: 0, isTextBox: true });
  s.addText("Limits and next steps", { x: x2, y: 1.75, w: col, h: 0.45, fontSize: 20, bold: true, color: C.accent3, margin: 0, isTextBox: true });
  const done = ["Controller runs in simulator and on Kubernetes", "Forecast high enough 92% on unseen days",
                "Fair benchmark; KEDA re-tuned; LSTM and MLP tried", "14–19% fewer server-hours than KEDA (simulated)"];
  const limits = ["Language model only; vision not tested", "Savings simulated: next, real GPUs",
                  "Laptop: works, cannot show savings", "Retrain as traffic changes"];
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
