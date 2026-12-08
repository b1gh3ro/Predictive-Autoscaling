// Builds the evaluation (review) deck: problem, objectives, solution, architecture, flow, approach,
// technologies and results so far. Same look as build.js.
// Sized for projection: body text 18 pt or more, table cells and diagram labels 16 pt or more, about 50 words
// per slide. Detail that does not fit on a slide lives in its speaker notes.
// Usage (from this folder):  npm install pptxgenjs && PPTX_SKILL=<pptx skill folder> node build_review.js
// Output: ../docs/D12-Evaluation-Review.pptx. Charts come from ../docs/figures.
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const FIG = path.resolve(__dirname, "../docs/figures");
const OUT = path.resolve(__dirname, "../docs/D12-Evaluation-Review.pptx");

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
const SPEAKERS = (n) => n <= 4 ? "Mohammed Mujtabaa" : n <= 10 ? "Nanditha Azmera" : "Mohammed Saad";
const HANDOVER = {
  4: "NEXT: switch to the Literature Survey deck (Mujtabaa presents it), then come back to slide 5 of this deck.",
  10: "HAND OVER: \"Now Saad will show the technologies, what we built and the results.\"",
  18: "CLOSE: \"Thank you. We are happy to take questions.\"",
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
pres.title = "Predictive Autoscaling for Containerized LLM and Vision Model Services: evaluation review";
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

function table(s, rows, x, y, w, colW, size) {
  const head = THEME.colors.lt2, ink = THEME.colors.dk1;
  const data = rows.map((r, i) => r.map((cell, j) => {
    const bold = i === 0 || (typeof cell === "object" && cell.bold);
    const text = typeof cell === "object" ? cell.text : cell;
    return { text, options: { bold, color: ink, align: j === 0 ? "left" : (colW.length > 2 ? "right" : "left"),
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
section = "The problem";
pres.addSection({ title: section });
{
  const s = pres.addSlide({ masterName: "DARK", sectionTitle: section });
  s.addText("PROJECT D12 · EVALUATION REVIEW", { x: M, y: 0.9, w: CW, h: 0.4, fontSize: 14, bold: true, color: C.accent3, charSpacing: 3, margin: 0, isTextBox: true });
  s.addText("Predictive Autoscaling for Containerized LLM and Vision Model Services", { placeholder: "title", y: 1.75, h: 2.3, fontSize: 44 });
  s.addText("Problem · objectives · solution · architecture · approach · technologies · results so far",
            { x: M, y: 4.15, w: CW, h: 0.85, fontSize: 20, color: C.accent4, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "Team", options: { bold: true, color: C.accent3, breakLine: true } },
             { text: "Mohammed Mujtabaa (100523733071) · Nanditha Azmera (100523729055) · Mohammed Saad (100523733069)", options: { color: C.background1 } }],
            { x: M, y: 5.1, w: CW, h: 0.9, fontSize: 16, margin: 0, valign: "top", paraSpaceAfter: 4, isTextBox: true });
  s.addText("Centre of Excellence in Artificial Intelligence and Machine Learning, University College of Engineering, Osmania University (UCEOU)", { placeholder: "body" });
  s.addNotes("Introduce the team and the project in one sentence: we built an autoscaler that predicts how busy an AI chatbot service will be in the next minute and starts servers before the rush, instead of after it. This review answers five questions in order: what the problem is, what our objectives are, what our solution is, how we approached it and with which technologies, and what we have achieved so far.\n\nLikely question: what does autoscaling mean? Answer: automatically changing how many copies of a server are running, so there are enough when traffic is high and few when it is low.");
}

// ================================================================ 2 problem statement
{
  const s = slide(false, "Problem statement", "Project D12, as assigned",
    "Read the assigned problem statement. In plain words: AI model services run in containers on Kubernetes. The number of server copies, called replicas, has to follow the traffic. If there are too few, users wait. If there are too many, we pay for idle servers. And a new server takes time to start, which is the cold start. The task is to predict surges so servers are ready in time, without keeping many idle ones.\n\nThe key words on the slide, in full: a replica is one running copy of the model server. Autoscaling is changing the number of replicas automatically as traffic changes. Cold start is the time a new replica needs before it can answer, about 50 seconds on a GPU. Overprovisioning is keeping more replicas than needed: paid for, but idle.\n\nLikely question: what is a container? Answer: a packaged program with everything it needs to run, so it runs the same everywhere. Docker builds and runs containers; Kubernetes runs many of them across machines and keeps the right number running.");
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: M, y: TOP, w: CW, h: 2.7, rectRadius: 0.08, fill: { color: C.background2 }, line: { color: C.accent6, width: 0.75 }, objectName: "statement box" });
  s.addText([
    { text: "D 12. Predictive Autoscaling for Containerized LLM and Vision Model Services", options: { fontSize: 22, bold: true, color: C.text1, breakLine: true } },
    { text: "Design a predictive autoscaling framework for Docker and Kubernetes-based model services that anticipates workload surges and scales replicas proactively while minimizing cold-start and overprovisioning costs.", options: { fontSize: 20, color: C.text2 } },
  ], { x: M + 0.35, y: TOP + 0.25, w: CW - 0.7, h: 2.25, valign: "top", margin: 0, paraSpaceAfter: 10, isTextBox: true });
  const words = [
    ["Replica", "one copy of the model server"],
    ["Cold start", "about 50 s before it can answer"],
    ["Overprovisioning", "idle replicas we still pay for"],
  ];
  const gap = 0.3, w = (CW - 2 * gap) / 3;
  words.forEach((wd, i) => card(s, M + i * (w + gap), 4.7, w, 1.85, { head: wd[0], body: wd[1], headColor: C.accent2 }));
}

// ================================================================ 3 the problem in plain words
{
  const s = slide(false, "The problem: today’s autoscalers add servers after the rush",
    "HPA and KEDA, Kubernetes’ two standard autoscalers, are both reactive: they act on the load they see now",
    "Walk through the timeline. A burst of requests arrives. Real chatbot traffic is bursty: in the trace we use, arrivals vary 13 times more than random arrivals would. Kubernetes' autoscaler checks the load, at most every 15 seconds for the HPA, sees it, and orders servers for the load it sees now. But a new server needs about fifty seconds to load the model before it can answer, and it holds its GPU while loading. So help arrives about a minute later, and until then requests queue and users wait. Every surge means a minute of slow answers. The usual fix is to keep spare servers running all the time; GPU servers are expensive, and spares are paid for all day. That is the trade-off we attack.\n\nHPA means Horizontal Pod Autoscaler, Kubernetes' built-in autoscaler, usually driven by CPU use. KEDA is a popular add-on that scales on other signals, here the number of requests waiting.\n\nLikely question: why not just start servers faster? Answer: loading a large model onto a GPU takes tens of seconds; you can shorten it but not remove it. Our test with different startup times shows the slower the start, the more prediction helps.");
  const steps = [
    { kicker: "0 s", head: "A burst arrives" },
    { kicker: "up to 15 s", head: "Autoscaler notices" },
    { kicker: "+ about 50 s", head: "New servers load the model" },
    { kicker: "about 1 min later", head: "Help arrives, late", dark: true },
  ];
  const gap = 0.3, w = (CW - 3 * gap) / 4;
  steps.forEach((st, i) => {
    card(s, M + i * (w + gap), TOP + 0.1, w, 1.9, st);
    if (i < 3) arrow(s, M + i * (w + gap) + w + 0.03, TOP + 1.05, M + (i + 1) * (w + gap) - 0.03, TOP + 1.05, { color: C.accent2 });
  });
  card(s, M, 4.3, (CW - gap) / 2, 2.1, { head: "Run lean → users wait", headColor: C.accent2, body: "a minute of slow answers per surge" });
  card(s, M + (CW + gap) / 2, 4.3, (CW - gap) / 2, 2.1, { head: "Keep spares → pay for idle", headColor: C.accent2, body: "expensive GPU servers paid for all day" });
}

// ================================================================ 4 objectives
section = "Objectives and solution";
pres.addSection({ title: section });
{
  const s = slide(false, "Objectives",
    "The four objectives are the four deliverables of the problem statement",
    "Our four objectives are the four deliverables in the problem statement, each with a way to check it. One: a controller that decides the number of servers from a forecast, and the same code must run both in our simulation and on a real Kubernetes cluster. Two: a forecaster that predicts the load of the next minute from request rate, meaning how many requests arrive per second, and sequence length, meaning how long the questions and answers are in tokens, roughly words. Its 90 percent safe forecast has to be high enough about 90 percent of the time on days it has never seen. Three: compare against Kubernetes' two standard reactive autoscalers, CPU HPA and KEDA, fairly: each autoscaler is tried across all its settings, not one hand-picked setting. Four: measure what each autoscaler costs for the same answer speed: server-hours needed to answer 97, 98 and 99 percent of requests in time, on 14 days of real traffic.\n\nLikely question: what is a token? Answer: the unit a language model reads and writes, about three quarters of a word.");
  const rows = [
    ["1", "Predictive controller", "Same code runs in the simulator and on real Kubernetes"],
    ["2", "Forecaster (request rate + lengths)", "“90% safe” forecast holds on unseen days"],
    ["3", "Benchmark vs HPA and KEDA", "Every autoscaler tried across all its settings"],
    ["4", "Cost–latency analysis", "Server-hours for 97 / 98 / 99% in time, 14 real days"],
  ];
  table(s, [["", "Objective", "How we check it"], ...rows.map(r => [r[0], { text: r[1], bold: true }, r[2]])],
        M, TOP + 0.1, CW, [0.6, 4.4, CW - 5.0], 20);
}

// ================================================================ 5 solution in one picture
{
  const s = slide(false, "Our solution: forecast the next minute and order servers now",
    "Predictive = acts on the load it expects one startup time ahead",
    "Our solution in one picture. The top row is how Kubernetes works today: look at the load now, meaning requests waiting or CPU use, order servers for it after the surge has started, and they are ready about a minute later; users waited meanwhile. The bottom row is ours: every five seconds, forecast the busiest moment of the next minute, order servers for that forecast load now, and they are ready when the surge arrives, and released sooner after it. A minute is chosen because that is how long a new server takes to start plus the time to decide. The same forecast also says when the load is falling, so we can remove servers after one minute instead of Kubernetes' five.\n\nLikely question: what if the forecast is wrong? Answer: the controller never orders fewer servers than the load right now needs, so a low forecast is no worse than today's autoscaler; a high forecast costs at most a minute of extra servers.");
  const rowY = [TOP + 0.35, TOP + 2.3], bw = 3.2, bh = 1.3, gap = (CW - 2.3 - 3 * bw) / 2, x0 = M + 2.3;
  s.addText("Reactive (today)", { x: M, y: rowY[0], w: 2.1, h: bh, fontSize: 20, bold: true, color: C.text2, valign: "middle", margin: 0, isTextBox: true });
  s.addText("Predictive (ours)", { x: M, y: rowY[1], w: 2.1, h: bh, fontSize: 20, bold: true, color: C.accent2, valign: "middle", margin: 0, isTextBox: true });
  const reactive = ["See the load now", "Order servers", "Ready 1 min late"];
  const ours = ["Forecast the next minute", "Order servers now", "Ready for the surge"];
  [reactive, ours].forEach((row, r) => row.forEach((b, i) => {
    const x = x0 + i * (bw + gap);
    box(s, x, rowY[r], bw, bh, b, null, r === 0 ? "base" : (i === 2 ? "dark" : "ours"), 20);
    if (i < 2) arrow(s, x + bw + 0.05, rowY[r] + bh / 2, x + bw + gap - 0.05, rowY[r] + bh / 2, { color: r ? C.accent2 : C.text2 });
  }));
  para(s, [{ text: "Key idea: ", options: { bold: true, color: C.text1 } },
           { text: "a server needs about a minute to help, so order it for the load one minute ahead." }], M, 5.6, CW, 0.9, 20);
}

// ================================================================ 6 architecture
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

// ================================================================ 9 forecaster: why
{
  const s = slide(false, "Why this method: it beat the alternatives",
    "SIMULATED · server-hours over the 14 test days to answer 97 / 98 / 99% of requests in time · lower is better",
    "Why we chose this method. The data is a table of numbers, the inputs interact, for example many requests that are also long, and a forecast must be very fast. Gradient-boosted trees handle that with no tuning of scales. A quantile version gives us a safety dial: 0.5 is cheap but risky, 0.99 is safe but dearer. And it is fast: 0.13 ms per forecast.\n\nWe did not only assume it works: we compared four ways of deciding, all run through the same controller on the same unseen days. No forecast, the next minute equals now, which is what KEDA does. A smoothed average with a safety margin, called EWMA-UCB, which needs no training. Our model with arrival counts only. And our model with question and answer lengths added. Read the table: the trained model is cheapest at every level, and the length features add 1 to 6 percent, most at the strictest target; most of the signal is in the arrival rate.\n\nLikely question: did you try deep learning, like an LSTM? Answer: no. We chose the simplest method that met the target, and its forecasts are high enough 92 percent of the time when asked for 90. The remaining gap to a perfect forecast comes from bursts that start from nothing, which no model can see coming from these signals.");
  card(s, M, TOP, 4.2, 4.8, { kicker: "WHY GRADIENT-BOOSTED TREES",
    head: "Fits the problem", body: "numbers that interact\nquantile = safety dial\n0.13 ms per forecast", kickerColor: C.accent2 });
  const x = M + 4.5, w = W - M - x;
  table(s, [
    ["Method", "97%", "98%", "99%"],
    ["No forecast (KEDA)", "757", "807", "1102"],
    ["Smoothed average (EWMA-UCB)", "732", "840", "1554"],
    ["Ours, arrivals only", "622", "702", "968"],
    [{ text: "Ours, + lengths", bold: true }, { text: "615", bold: true }, { text: "693", bold: true }, { text: "914", bold: true }],
  ], x, TOP, w, [w - 3.3, 1.1, 1.1, 1.1], 20);
  para(s, [{ text: "Cheapest at every level; lengths add 1–6%.", options: { bold: true, color: C.text1 } }], x, 5.1, w, 0.8, 20);
}

// ================================================================ 10 approach
section = "Approach and technologies";
pres.addSection({ title: section });
{
  const s = slide(false, "Our approach, step by step",
    "Each step is one command: uv run python -m autoscaler <fetch-trace | train | benchmark | sensitivity | unseen | demo>",
    "How we approached it, in six steps. One: build a small real Kubernetes cluster on the laptop with real model servers, and measure how fast a server answers and how fast HPA and KEDA react. Two: a laptop cannot show savings, because all servers share one CPU, so we built a simulator, a program that replays traffic against pretend servers whose speed is the speed we measured, with a 50 second start. Three: train the forecaster on days 0 to 39 of real traffic, tune it on days 40 to 46, and test it on days 47 to 60, which it never saw. Four: run every autoscaler across its settings on those 14 days and compare cost at equal speed. Five: run our controller for real on the cluster against KEDA, with the same traffic. Six: check the same model on later traffic from the same service, six weeks and seven months later.\n\nSteps 1 and 5 are measured; steps 3, 4 and 6 are simulated.\n\nLikely question: why trust a simulator? Answer: its server speed and autoscaler timings are measured, the traffic is real, and the only assumption is the 50 second startup; we also tested 10 and 120 seconds.");
  const steps = [
    ["1. Measure", "real servers, laptop cluster"],
    ["2. Simulate", "measured speed, 50 s start"],
    ["3. Train and test", "days 0–39 · 40–46 · unseen 47–60"],
    ["4. Benchmark", "cost at equal speed"],
    ["5. Run for real", "vs KEDA on the cluster"],
    ["6. Later traffic", "6 weeks and 7 months later"],
  ];
  const gap = 0.6, w = (CW - 2 * gap) / 3, h = 1.75, ys = [TOP + 0.05, TOP + 0.05 + h + 0.7];
  steps.forEach((st, i) => {
    const row = i < 3 ? 0 : 1, col = row === 0 ? i : 5 - i;       // snake: row 2 runs right to left
    const x = M + col * (w + gap), y = ys[row];
    box(s, x, y, w, h, st[0], st[1], i === 4 ? "dark" : "ours", 20);
    if (i === 2) arrow(s, x + w / 2, y + h + 0.05, x + w / 2, ys[1] - 0.05, { color: C.accent2 });
    else if (i < 5 && row === 0) arrow(s, x + w + 0.05, y + h / 2, x + w + gap - 0.05, y + h / 2, { color: C.accent2 });
    else if (i < 5) arrow(s, x - 0.05, y + h / 2, x - gap + 0.05, y + h / 2, { color: C.accent2 });
  });
  label(s, "MEASURED: 1, 5 · SIMULATED: 3, 4, 6", M, ys[1] + h + 0.2, CW, { size: 18, color: C.text1, h: 0.45 });
}

// ================================================================ 11 technologies
{
  const s = slide(false, "Technologies we use",
    "All versions are pinned (fixed), so every result can be rerun exactly",
    "The technologies, grouped. Python 3.12 for everything, with uv to install exact versions of every library; pytest runs the tests and ruff checks the code. NumPy for fast array maths over days of traffic, scikit-learn's gradient-boosted trees for the forecaster, matplotlib for the charts.\n\nFor containers: Docker runs containers; kind runs a whole Kubernetes cluster inside Docker on the laptop; Helm installs ready-made packages into Kubernetes. The model server is llama.cpp, which runs a language model on a CPU, with Qwen 2.5, a small 0.5 billion parameter model compressed to 4 bits so it fits on a laptop.\n\nFor monitoring and baselines: Prometheus collects metrics every 5 seconds, Grafana shows them as dashboards, and KEDA and the CPU-based HPA are the autoscalers we compare against.\n\nThe data is BurstGPT, a public recording of real requests to an Azure OpenAI chatbot service. One config.yaml file (YAML) holds every setting, and httpx sends real requests in the live run.\n\nWhy each, in short: uv gives exact versions; scikit-learn, NumPy and matplotlib give the model, the maths and the charts; Docker, kind and Helm give a real cluster on a laptop; llama.cpp runs a small model on a CPU; Prometheus, Grafana, KEDA and HPA give the metrics and the baselines; BurstGPT is real chatbot traffic.\n\nLikely question: why CPU and not GPU? Answer: we had no GPU; that is why savings are measured in the simulator and the GPU startup time is an assumption.");
  const groups = [
    { kicker: "LANGUAGE AND TOOLS", head: "Python 3.12 · uv" },
    { kicker: "FORECASTING", head: "scikit-learn · NumPy · matplotlib" },
    { kicker: "CONTAINERS", head: "Docker · Kubernetes (kind) · Helm" },
    { kicker: "MODEL SERVER", head: "llama.cpp · Qwen2.5-0.5B" },
    { kicker: "MONITORING AND BASELINES", head: "Prometheus · Grafana · KEDA · HPA" },
    { kicker: "DATA AND SETTINGS", head: "BurstGPT · YAML · httpx" },
  ];
  const gap = 0.3, w = (CW - 2 * gap) / 3, h = 2.3;
  groups.forEach((g, i) => card(s, M + (i % 3) * (w + gap), TOP + Math.floor(i / 3) * (h + gap), w, h, { ...g, headSize: 24 }));
}

// ================================================================ 12 evaluation setup
section = "Results so far";
pres.addSection({ title: section });
{
  const s = slide(false, "How we measure success",
    "SLO = service level objective, the speed target a request must meet",
    "How we judge the autoscalers. Speed: we call a request answered in time if its first word appears within five times what it takes on an idle server, and every following word within a tenth of a second. That target is called the SLO, the service level objective. Cost: server-hours, called replica-hours, one server running for one hour. The comparison: we ask how many server-hours each autoscaler needs to answer 97, 98 or 99 percent of requests in time. The autoscalers: a fixed fleet, CPU HPA, KEDA, a smoothed average with a safety margin (EWMA-UCB), ours, and a perfect-forecast oracle. Every autoscaler is run across its whole range of settings and read at the same speed, so nobody is judged at a bad setting. The oracle is our controller given the true future, a best possible bound no real system reaches. Traffic: BurstGPT, 61 days of a real chatbot service; we test on the last 14 days, 316,224 requests.\n\nKubernetes' HPA is rebuilt in the simulator from its documented rules: a 15 second check, 10 percent tolerance, and a 300 second wait before scaling down.\n\nLikely question: why compare at equal speed? Answer: any autoscaler can be cheaper by being slower; comparing cost at the same speed is the only fair way.");
  table(s, [
    ["Question", "Our answer"],
    ["In time?", "First word ≤ 5× idle time; each next word ≤ 0.1 s"],
    ["Cost?", "Server-hours: one server for one hour"],
    ["Compared how?", "Server-hours to answer 97 / 98 / 99% in time"],
    ["Which autoscalers?", "Fixed fleet, CPU HPA, KEDA, EWMA-UCB, ours, oracle"],
    ["Traffic?", "BurstGPT, last 14 days (316,224 requests)"],
  ], M, TOP + 0.1, CW, [3.3, CW - 3.3], 20);
}

// ================================================================ 13 forecast accuracy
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

// ================================================================ 14 cost result
{
  const s = slide(false, "Result 2: same speed, 14–19% fewer server-hours than KEDA",
    "SIMULATED · 316,224 requests, unseen days 47–60 · server speed measured, 50 s startup assumed",
    "The main result. The chart has cost going up and slow requests going right, so lower-left is better; each line is one autoscaler across its settings. Ours, in orange, is below every reactive one. Read at equal speed in the table, in server-hours over 14 days: to answer 98 percent in time, KEDA needs 807 server-hours, we need 693, 14 percent fewer; 19 percent fewer at 97 and 17 percent at 99. Any autoscaler beats a fixed fleet by two to four times. The perfect-forecast oracle needs about 465, so there is still room for a better forecast. Most of our saving comes from removing servers sooner after a surge: Kubernetes waits 300 seconds, our forecast lets us wait 60.\n\nLikely question: is the saving real or simulated? Answer: simulated, with measured server speed and real traffic. On the laptop cluster it cannot show, because servers share one CPU.");
  table(s, [
    ["In time", "97%", "98%", "99%"],
    ["Fixed fleet", "1739", "2738", "3622"],
    ["CPU HPA", "718", "879", "1157"],
    ["KEDA", "757", "807", "1102"],
    [{ text: "Ours", bold: true }, { text: "615", bold: true }, { text: "693", bold: true }, { text: "914", bold: true }],
    ["Oracle", "461", "463", "465"],
  ], M, TOP, 5.4, [1.8, 1.2, 1.2, 1.2], 20);
  para(s, [{ text: "vs KEDA: 19%, 14%, 17% fewer. Mostly from removing servers sooner (60 s, not 300 s)." }], M, 5.0, 5.4, 1.6, 20);
  chart(s, "frontier.png", "Line chart of cost in server-hours against the share of requests answered too slowly, one curve per autoscaler. Our controller's curve lies below KEDA, CPU HPA and EWMA-UCB at every level; the oracle's line is far lower, near 465 server-hours", 6.3, TOP, 6.4);
}

// ================================================================ 15 real cluster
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

// ================================================================ 16 later traffic
{
  const s = slide(false, "Result 4: the saving holds 6 weeks later, not 7 months later",
    "SIMULATED · later traffic the model never saw, not retrained · server-hours at equal speed",
    "Later traffic from the same service, never seen, with the model not retrained. Six weeks later the forecast was high enough 90 percent of the time when asked for 90, against 6 percent for assuming the next minute equals now, and the saving holds: 11 to 15 percent fewer server-hours than KEDA. KEDA needed 1525, 1527 and 1665 server-hours for 97, 98 and 99 percent in time; ours needed 1303, 1340 and 1478. Seven months later the traffic had changed: the forecast was high enough only 78 percent of the time (8 percent for next minute equals now); KEDA needed 1957, 1957 and 4811, ours 1902, 2054, and did not reach 99 percent. So the old model no longer saved. Retrained on that traffic, its forecast was reliable again, high enough 92 percent of the time. So in practice the model must be retrained regularly.\n\nLikely question: why did it fail seven months later? Answer: the traffic became much burstier; the model's error grew about six times. Every forecasting model must be retrained when traffic changes.");
  const c0 = 4.3, c1 = (CW - c0) / 2;
  table(s, [
    ["", "6 weeks later", "7 months later"],
    ["Forecast high enough", "90%", "78%"],
    ["“Next minute = now”", "6%", "8%"],
    ["KEDA, 97 / 98 / 99%", "1525 / 1527 / 1665", "1957 / 1957 / 4811"],
    [{ text: "Ours, 97 / 98 / 99%", bold: true }, { text: "1303 / 1340 / 1478", bold: true }, { text: "1902 / 2054 / not reached", bold: true }],
  ], M, TOP + 0.1, CW, [c0, c1, c1], 20);
  para(s, [{ text: "6 weeks: 11–15% fewer than KEDA. 7 months: no saving until retrained (then 92% again).", options: { bold: true, color: C.text1 } }], M, 5.0, CW, 1.0, 20);
}

// ================================================================ 17 scope and limits
section = "Status";
pres.addSection({ title: section });
{
  const s = slide(false, "Scope and limits, stated honestly",
    "Every number reruns identically from config.yaml and its fixed random seed",
    "What we did not do, said plainly. One: the title mentions vision models; we built and tested only a language model service. The controller only needs request counts, so it should apply to an image model too, but the length inputs would change, for example to image size, and we have not tested it. Two: the savings come from a simulator, because no GPU was available. Server speed is measured on a CPU server; the 50 second GPU startup is assumed, and 10 and 120 seconds were also tested. Three: the laptop cluster shows the controller works, but not the savings: laptop servers share one CPU, so on the real cluster it used 16 percent more servers for about the same speed. Four: the model must be retrained as traffic changes: it still saved 11 to 15 percent six weeks later, but not seven months later until retrained. And even our forecaster is far from the perfect oracle: bursts that start from nothing stay hard to predict from load numbers alone; a perfect forecast would need about 465 server-hours where we need 615 to 914.\n\nLikely question: what would you do next with more resources? Answer: run it on real GPU servers to confirm the saving, and test it on an image model.");
  const items = [
    { head: "Vision models not tested", body: "only a language model service" },
    { head: "Savings are simulated", body: "no GPU; 50 s startup assumed" },
    { head: "Laptop: works, no saving", body: "servers share one CPU" },
    { head: "Retraining needed", body: "saved at 6 weeks, not at 7 months" },
  ];
  const gap = 0.3, w = (CW - gap) / 2, h = 2.25;
  items.forEach((it, i) => card(s, M + (i % 2) * (w + gap), TOP + 0.05 + Math.floor(i / 2) * (h + gap), w, h, { ...it, headSize: 24, bodySize: 20 }));
}

// ================================================================ 18 status / conclusion
{
  const s = slide(true, "Status: all four objectives are built and tested", "Project D12 · code, results and documents in the project repository",
    "To close: all four objectives are done. The controller runs unchanged in the simulator and on real Kubernetes, where it started and removed real servers. The forecaster uses request-rate and length inputs; on 14 unseen days its 90 percent safe forecast was high enough 92 percent of the time. The benchmark against HPA and KEDA is complete: every autoscaler tried across its settings, plus a perfect-forecast bound. And the cost-latency analysis shows 14 to 19 percent fewer server-hours than KEDA at the same speed, in simulation, and 11 to 15 percent on traffic six weeks later; the saving comes mostly from removing servers sooner. Limits as on the previous slide. Then invite questions.\n\nLikely question: can you show it running? Answer: yes, uv run python -m autoscaler simulate runs a simulation, and uv run python -m autoscaler demo runs it on the real cluster for a few minutes.");
  const points = [
    ["Predictive controller", "runs in the simulator and on real Kubernetes"],
    ["Forecasting module", "“90% safe” forecast was high enough 92% on unseen days"],
    ["Benchmark vs HPA and KEDA", "every autoscaler across its settings, plus an oracle"],
    ["Cost–latency analysis", "14–19% fewer server-hours than KEDA (simulated)"],
  ];
  points.forEach((pt, i) => {
    const y = 1.6 + i * 1.28;
    s.addText("✓", { x: M, y, w: 0.7, h: 1.1, fontSize: 32, bold: true, color: C.accent3, valign: "top", margin: 0, isTextBox: true });
    s.addText([{ text: pt[0], options: { fontSize: 24, bold: true, color: C.background1, breakLine: true } }, { text: pt[1], options: { fontSize: 20, color: C.accent4 } }],
              { x: M + 0.8, y, w: CW - 0.8, h: 1.15, valign: "top", margin: 0, paraSpaceAfter: 3, isTextBox: true });
  });
}

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("written " + OUT);
})();
