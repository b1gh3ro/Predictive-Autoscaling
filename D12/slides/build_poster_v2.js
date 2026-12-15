// Version 2 of the poster: results rewritten after the extra experiments (tuned KEDA, a no-ML rule, MLP and LSTM,
// the train/serve-skew fix, more seeds).
// Builds the A3 landscape poster (420 x 297 mm) with the seven parts the HoD asked for: problem statement, state of
// the art, how our approach differs, architecture, implementation, results, interpretation of results.
// Same colours and fonts as the decks. Charts are the 300 dpi copies in ../docs/figures/print.
// Usage (from this folder):  PPTX_SKILL=<pptx skill folder> node build_poster_v2.js
// Output: ../docs/D12-Poster-A3-v2.pptx (export it to PDF in PowerPoint for printing: File > Export > PDF).
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const FIG = path.resolve(__dirname, "../docs/figures/print");
const OUT = path.resolve(__dirname, "../docs/D12-Poster-A3-v2.pptx");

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
// Robustness line for the results paragraph: results/robustness.json.
const ROBUST_LINE = "seeds 1–2: 18–29% fewer than KEDA; 6 weeks later, not retrained: 17–18% fewer, and 6–13% below the no-ML rule.";

const W = 16.54, H = 11.69;                 // A3 landscape, inches
pres.defineLayout({ name: "A3_LANDSCAPE", width: W, height: H });
pres.layout = "A3_LANDSCAPE";
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "Predictive Autoscaling for Containerized LLM and Vision Model Services: poster";
pres.author = "Project D12";
const C = pres.SchemeColor;

const M = 0.45, G = 0.35, CWID = (W - 2 * M - 2 * G) / 3;   // margin, gutter, column width
const COL = [M, M + CWID + G, M + 2 * (CWID + G)];
const BODY = 13;                                            // body text size, pt

const s = pres.addSlide();
s.background = { color: THEME.colors.lt1 };

// ---------------------------------------------------------------- helpers

// Section heading: a numbered orange circle and the heading, with a thin rule under it.
function heading(n, text, x, y, w) {
  s.addShape(pres.shapes.OVAL, { x, y, w: 0.42, h: 0.42, fill: { color: C.accent2 }, line: { color: C.accent2 }, objectName: "section number" });
  s.addText(String(n), { x, y, w: 0.42, h: 0.42, fontSize: 16, bold: true, color: C.background1, align: "center", valign: "middle", margin: 0, isTextBox: true });
  s.addText(text, { x: x + 0.55, y: y - 0.02, w: w - 0.55, h: 0.46, fontSize: 21, bold: true, color: C.text1, valign: "middle", margin: 0, isTextBox: true });
  s.addShape(pres.shapes.LINE, { x, y: y + 0.55, w, h: 0, line: { color: C.accent6, width: 1 }, objectName: "rule" });
  return y + 0.62;
}

// Paragraph runs: strings, or [text, {options}] pairs.
function text(runs, x, y, w, h, o = {}) {
  const r = runs.map((t) => (typeof t === "string" ? { text: t, options: {} } : { text: t[0], options: t[1] }));
  s.addText(r, { x, y, w, h, fontSize: o.size || BODY, color: o.color || C.text2, valign: "top", margin: 0,
                 paraSpaceAfter: o.space ?? 4, align: o.align || "left", isTextBox: true });
}

// Bulleted list; each item is a string or an array of runs ([text, options] pairs).
function bullets(items, x, y, w, h, size) {
  const runs = [];
  items.forEach((it, i) => {
    const parts = typeof it === "string" ? [[it, {}]] : it;
    parts.forEach((p, j) => runs.push({ text: p[0], options: { ...p[1], bullet: j === 0 ? { indent: 14 } : undefined,
      breakLine: j === parts.length - 1 && i < items.length - 1 } }));
  });
  s.addText(runs, { x, y, w, h, fontSize: size || BODY, color: C.text2, valign: "top", margin: 0, paraSpaceAfter: 5, isTextBox: true });
}

function box(x, y, w, h, head, body, kind, size) {
  const st = {
    ours: { fill: C.background1, line: C.accent2, head: C.accent2, width: 1.75 },
    k8s: { fill: C.background2, line: C.accent1, head: C.accent1, width: 1.25 },
    dark: { fill: C.text1, line: C.text1, head: C.background1, body: C.accent4, width: 1 },
    base: { fill: C.background1, line: C.text2, head: C.text2, width: 1, dash: "dash" },
  }[kind];
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.06, fill: { color: st.fill },
    line: { color: st.line, width: st.width, dashType: st.dash || "solid" }, objectName: "diagram box" });
  const runs = [{ text: head, options: { bold: true, fontSize: size || 13, color: st.head, breakLine: !!body } }];
  if (body) runs.push({ text: body, options: { fontSize: 11, color: st.body || C.text2 } });
  s.addText(runs, { x: x + 0.05, y, w: w - 0.1, h, align: "center", valign: "middle", margin: 0, isTextBox: true, objectName: "diagram box text" });
}

function arrow(x1, y1, x2, y2, o = {}) {
  s.addShape(pres.shapes.LINE, { x: Math.min(x1, x2), y: Math.min(y1, y2), w: Math.abs(x2 - x1), h: Math.abs(y2 - y1),
    flipH: x2 < x1, flipV: y2 < y1, objectName: "arrow",
    line: { color: o.color || C.accent2, width: 1.75, dashType: o.dash ? "dash" : "solid", endArrowType: "triangle" } });
}

function table(rows, x, y, w, colW, o = {}) {
  const data = rows.map((r, i) => r.map((cell, j) => {
    const bold = i === 0 || (typeof cell === "object" && cell.bold);
    return { text: typeof cell === "object" ? cell.text : cell,
             options: { bold, color: THEME.colors.dk1, align: j === 0 || o.left ? "left" : "right",
                        fill: { color: i === 0 ? THEME.colors.lt2 : (o.highlight === i ? "FBEDE5" : "FFFFFF") } } };
  }));
  s.addTable(data, { x, y, w, colW, fontSize: o.size || 12, border: { type: "solid", color: THEME.colors.accent6, pt: 0.75 },
                     margin: [0.03, 0.07, 0.03, 0.07], valign: "middle" });
}

// A stat tile: big number over a short label.
function stat(x, y, w, h, big, label, tag) {
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.06, fill: { color: C.background2 }, line: { color: C.accent6, width: 0.75 }, objectName: "stat tile" });
  s.addText([{ text: big, options: { fontSize: 30, bold: true, color: C.accent2, breakLine: true } },
             { text: label, options: { fontSize: 12, color: C.text1, breakLine: true } },
             { text: tag, options: { fontSize: 10, bold: true, color: C.accent1, charSpacing: 1 } }],
            { x: x + 0.1, y: y + 0.08, w: w - 0.2, h: h - 0.16, align: "center", valign: "middle", margin: 0, paraSpaceAfter: 2, isTextBox: true });
}

// ---------------------------------------------------------------- header band
s.addShape(pres.shapes.RECTANGLE, { x: 0, y: 0, w: W, h: 1.85, fill: { color: C.text1 }, line: { color: C.text1 }, objectName: "header band" });
s.addText("PROJECT D12", { x: M, y: 0.25, w: 4, h: 0.3, fontSize: 13, bold: true, color: C.accent3, charSpacing: 3, margin: 0, isTextBox: true });
s.addText("Predictive Autoscaling for Containerized LLM and Vision Model Services",
          { x: M, y: 0.55, w: W - 2 * M, h: 0.65, fontSize: 34, bold: true, color: C.background1, margin: 0, valign: "middle", isTextBox: true });
s.addText([{ text: "Mohammed Mujtabaa (100523733071) · Nanditha Azmera (100523729055) · Mohammed Saad (100523733069)", options: { color: C.background1, breakLine: true } },
           { text: "Centre of Excellence in Artificial Intelligence and Machine Learning, University College of Engineering, Osmania University (UCEOU)", options: { color: C.accent4 } }],
          { x: M, y: 1.22, w: W - 2 * M, h: 0.55, fontSize: 13, margin: 0, valign: "top", paraSpaceAfter: 2, isTextBox: true });

const TOPY = 2.05;

// ---------------------------------------------------------------- column 1: problem, state of the art, how ours differs
{
  const x = COL[0], w = CWID;
  let y = heading(1, "Problem statement", x, TOPY, w);
  text([["Design a predictive autoscaling framework for Docker and Kubernetes-based model services that anticipates workload surges and scales replicas proactively while minimizing cold-start and overprovisioning costs.", { italic: true }]],
       x, y, w, 1.0);
  y += 1.05;
  const steps = [["0 s", "burst arrives"], ["≤ 15 s", "autoscaler notices"], ["+ ~50 s", "new server loads model"], ["~1 min", "help arrives, late"]];
  const bw = (w - 3 * 0.2) / 4;
  steps.forEach((st, i) => {
    box(x + i * (bw + 0.2), y, bw, 0.85, st[0], st[1], i === 3 ? "dark" : "base", 13);
    if (i < 3) arrow(x + i * (bw + 0.2) + bw + 0.02, y + 0.425, x + (i + 1) * (bw + 0.2) - 0.02, y + 0.425);
  });
  y += 0.95;
  text([["Today’s autoscalers (Kubernetes HPA, KEDA) react to the load now. ", {}],
        ["Run lean → users wait a minute per surge. Keep spares → pay for idle GPUs all day.", { bold: true, color: C.text1 }]], x, y, w, 0.7);
  y += 0.75;

  y = heading(2, "State of the art", x, y, w);
  table([
    ["Work", "Approach", "Gap for LLM bursts"],
    ["HPA, KEDA [15, 16]", "scale on load now", "late by startup"],
    ["Roy; CloudScale [2, 3]", "forecast + hand pad", "fixed margin"],
    ["Serverless in the Wild [6]", "pre-warm functions", "small functions"],
    ["MArk [7]", "rate forecast", "ignores length"],
    ["ServerlessLLM [10]", "load models faster", "still reacts"],
    ["Llumnix [11]", "move requests", "no forecast"],
  ], x, y, w, [1.95, 1.6, w - 3.55], { left: true, size: 11.5 });
  y += 1.95;
  text([["[n] = reference in our literature survey (14 papers, 2 tools).", { italic: true }]], x, y, w, 0.3, { size: 10.5 });
  y += 0.35;

  y = heading(3, "How our approach is different", x, y, w);
  bullets([
    [["Forecast one startup time ahead: ", { bold: true, color: C.text1 }], ["order servers for the busiest moment of the next 60 s, now.", {}]],
    [["A percentile, not one number: ", { bold: true, color: C.text1 }], ["quantile loss gives one dial between cost and speed.", {}]],
    [["Request lengths as inputs: ", { bold: true, color: C.text1 }], ["question and answer tokens, not only counts.", {}]],
    [["Fair test: ", { bold: true, color: C.text1 }], ["every autoscaler across all its settings, compared at equal speed on real LLM traffic.", {}]],
  ], x, y, w, H - 0.6 - y, 12);
}

// ---------------------------------------------------------------- column 2: architecture, implementation
{
  const x = COL[1], w = CWID;
  let y = heading(4, "Architecture", x, TOPY, w);
  // row 1: load generator -> kubernetes cluster
  box(x, y + 0.2, 1.35, 0.95, "Load generator", "real BurstGPT traffic", "ours");
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x: x + 1.65, y, w: w - 1.65, h: 1.35, rectRadius: 0.05, fill: { color: C.background1 },
    line: { color: C.accent1, width: 1.25, dashType: "dash" }, objectName: "cluster frame" });
  s.addText("Kubernetes (kind)", { x: x + 1.75, y: y + 0.02, w: 2.2, h: 0.28, fontSize: 11, italic: true, color: C.accent1, margin: 0, isTextBox: true });
  box(x + 1.8, y + 0.35, 1.05, 0.85, "Service", "one address", "k8s", 12);
  box(x + 3.1, y + 0.35, w - 3.25, 0.85, "llama.cpp pods ×1–4", "Qwen2.5-0.5B", "k8s", 12);
  arrow(x + 1.37, y + 0.67, x + 1.78, y + 0.77, { color: C.text2 });
  arrow(x + 2.87, y + 0.77, x + 3.08, y + 0.77, { color: C.text2 });
  // row 2: counters -> forecaster -> controller
  const y2 = y + 1.85, bw = (w - 2 * 0.3) / 3;
  box(x, y2, bw, 0.9, "Request counters", "arrivals, completions, tokens", "ours", 12);
  box(x + bw + 0.3, y2, bw, 0.9, "Forecaster", "peak of next 60 s", "dark", 12);
  box(x + 2 * (bw + 0.3), y2, bw, 0.9, "Controller", "⌈max(forecast, now) ÷ 3⌉", "ours", 12);
  arrow(x + 0.67, y + 1.17, x + 0.67, y2 - 0.02);
  arrow(x + bw + 0.02, y2 + 0.45, x + bw + 0.28, y2 + 0.45);
  arrow(x + 2 * bw + 0.32, y2 + 0.45, x + 2 * bw + 0.58, y2 + 0.45);
  arrow(x + 2 * (bw + 0.3) + bw / 2, y2 - 0.02, x + 2 * (bw + 0.3) + bw / 2, y + 1.37);
  text([["every 5 s", { italic: true, color: C.accent2 }]], x + 0.75, y + 1.35, 1.2, 0.3, { size: 11 });
  text([["kubectl scale", { italic: true, color: C.accent2 }]], x + 2 * (bw + 0.3) + bw / 2 + 0.08, y + 1.4, 1.4, 0.3, { size: 11 });
  y = y2 + 1.0;
  text(["The same controller code drives the simulator. Baseline: KEDA, fed by Prometheus every 5 s (one scaler at a time)."], x, y, w, 0.5, { size: 11.5 });
  y += 0.6;

  y = heading(5, "Implementation", x, y, w);
  text([["Forecaster", { bold: true, color: C.accent1 }]], x, y, w, 0.3);
  y += 0.3;
  bullets([
    "Gradient-boosted trees (scikit-learn), trained with quantile loss: q = 0.9 means “high enough 90% of the time”.",
    "25 inputs: arrivals per second over 7 windows (5 s to 15 min), load now, prompt and answer lengths.",
    "Output: busiest moment of the next 60 s, ~0.1 ms. Trained on what the controller sees live.",
    [["Example: ", { bold: true, color: C.text1 }], ["4 requests now, forecast 7 → ⌈7 ÷ 3⌉ = 3 servers, ordered now. Removed only after 60 s with no need.", {}]],
  ], x, y, w, 1.75, 12);
  y += 1.88;
  text([["How we test it", { bold: true, color: C.accent1 }]], x, y, w, 0.3);
  y += 0.3;
  bullets([
    "Data: BurstGPT, 61 days of a real Azure OpenAI chatbot. Train days 0–39, tune 40–46, test 47–60 (316,224 requests).",
    "Discrete-event simulator with the speed we measured on llama.cpp; 50 s GPU startup assumed (10 and 120 s also run).",
    "In time (SLO): first token ≤ 5× idle time, each next token ≤ 0.1 s. Cost: server-hours.",
    "Every autoscaler across all its settings (KEDA with 5 waits, a no-ML rule, MLP, LSTM); cost read at 97 / 98 / 99% in time.",
    "Stack: Python, scikit-learn, PyTorch, Docker, kind, llama.cpp, KEDA.",
  ], x, y, w, H - 0.6 - y, 12);
}

// ---------------------------------------------------------------- column 3: results, interpretation
{
  const x = COL[2], w = CWID;
  let y = heading(6, "Results", x, TOPY, w);
  const tw = (w - 2 * 0.15) / 3;
  stat(x, y, tw, 1.38, "~20%", "fewer server-hours than KEDA, same speed", "SIMULATED");
  stat(x + tw + 0.15, y, tw, 1.38, "5–7%", "saved by fixing our own train/serve flaw", "SIMULATED");
  stat(x + 2 * (tw + 0.15), y, tw, 1.38, "87 s", "2nd server ready (KEDA 136 s)", "MEASURED");
  y += 1.48;
  s.addImage({ path: path.join(FIG, "frontier_v2.png"), x: x + 0.85, y, w: w - 1.7, h: (w - 1.7) * 0.6,
               altText: "Cost in server-hours against share of slow answers, one curve per autoscaler; ours lies below KEDA and CPU HPA, the no-ML rule close to ours; the oracle is far lower near 465 server-hours" });
  y += (w - 1.7) * 0.6 + 0.08;
  const b = (t) => ({ text: t, bold: true });
  table([
    ["Server-hours, 14 days", "97%", "98%", "99%"],
    ["KEDA (default)", "757", "807", "1102"],
    ["KEDA (best wait)", "730", "807", "1091"],
    ["No-ML rule, our controller", "655", "711", "802"],
    [b("Ours"), b("587"), b("656"), b("850")],
    ["Oracle (perfect forecast)", "461", "463", "465"],
  ], x, y, w, [w - 2.4, 0.8, 0.8, 0.8], { highlight: 4, size: 11.5 });
  y += 1.66;
  text([["Flaw found and fixed: ", { bold: true, color: C.text1 }], ["trained on an ideal history, the model read queues as surges (forecast 28.5, true 8.75); retrained on what the controller sees: 5–7% fewer. ", {}],
        ["Other models: ", { bold: true, color: C.text1 }], ["MLP ties our trees, also in the controller; LSTM 4% worse. ", {}],
        ["Robust: ", { bold: true, color: C.text1 }], [ROBUST_LINE + " Startup 10 / 50 / 120 s: 9 / 19 / 28% saved.", {}]],
       x, y, w, 1.25, { size: 12 });
  y += 1.3;

  y = heading(7, "Interpretation of results", x, y, w);
  bullets([
    [["The controller does most of the work: ", { bold: true, color: C.text1 }], ["even a no-ML rule in it is 12–27% below KEDA. ML adds 8–10% at 97–98% (not 99%); on later traffic 6–13% at every level.", {}]],
    [["The limit is information: ", { bold: true, color: C.text1 }], ["at surge starts any model is high enough only ~60% of the time; a perfect forecast needs ~465 h.", {}]],
    [["Limits: ", { bold: true, color: C.text1 }], ["language model only; simulated with CPU-measured server speed; laptop shows it works, not the saving; retrain on drift.", {}]],
  ], x, y, w, H - 0.6 - y, 12);
}

// ---------------------------------------------------------------- footer
s.addText("SIMULATED results use real recorded traffic and measured server speed; MEASURED results come from the laptop Kubernetes cluster. Every number reruns from the project’s config.yaml.",
          { x: M, y: H - 0.42, w: W - 2 * M, h: 0.28, fontSize: 10, color: C.text2, margin: 0, valign: "middle", isTextBox: true });

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("written " + OUT);
})();
