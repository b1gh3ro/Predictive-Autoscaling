// Builds the literature-survey deck. Usage (from this folder):  PPTX_SKILL=<pptx skill folder> node build_litsurvey.js
// Output: ../docs/D12-Literature-Survey.pptx. Same theme and helpers as build.js.
const path = require("path");
const pptxgen = require("pptxgenjs");
const { applyTheme } = require(process.env.PPTX_SKILL + "/scripts/apply_theme.js");

const OUT = path.resolve(__dirname, "../docs/D12-Literature-Survey.pptx");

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
const HANDOVER = {
  13: "Show the reference slides briefly (a few seconds each), then hand over.",
  16: "NEXT: switch back to the Evaluation Review deck, slide 5. HAND OVER: \"Now Nanditha will explain our solution.\"",
};
{
  let n = 0;
  const addSlide = pres.addSlide.bind(pres);
  pres.addSlide = (opts) => {
    const s = addSlide(opts), i = ++n, addNotes = s.addNotes.bind(s);
    s.addNotes = (t) => addNotes(`SPEAKER: Mohammed Mujtabaa\n\n${t}` + (HANDOVER[i] ? `\n\n${HANDOVER[i]}` : ""));
    return s;
  };
}
pres.theme = { headFontFace: THEME.headFontFace, bodyFontFace: THEME.bodyFontFace };
pres.title = "Literature survey: predictive autoscaling for LLM services";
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
  if (o.kicker) runs.push({ text: o.kicker, options: { fontSize: 18, bold: true, color: dark ? C.accent3 : (o.kickerColor || C.accent1), breakLine: true } });
  if (o.big) runs.push({ text: o.big, options: { fontSize: o.bigSize || 40, bold: true, color: o.bigColor || C.accent1, breakLine: true } });
  if (o.head) runs.push({ text: o.head, options: { fontSize: o.headSize || 22, bold: true, color: dark ? C.background1 : (o.headColor || C.text1), breakLine: true } });
  if (o.body) runs.push({ text: o.body, options: { fontSize: o.bodySize || 18, color: dark ? C.accent4 : C.text2 } });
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

// A paper card: number and short name, venue, then the one-line idea and what it means for us.
// The full summary (problem, method, result, gap) goes into the speaker notes.
function paper(s, x, y, w, h, p) {
  s.addShape(pres.shapes.ROUNDED_RECTANGLE, { x, y, w, h, rectRadius: 0.08, fill: { color: C.background2 },
                                              line: { color: C.accent6, width: 0.75 }, objectName: "paper card" });
  const runs = [
    { text: `[${p.n}]  ${p.name}`, options: { fontSize: 26, bold: true, color: C.accent1, breakLine: true } },
    { text: p.venue, options: { fontSize: 18, italic: true, color: C.text2, breakLine: true } },
    { text: "Idea: ", options: { fontSize: 20, bold: true, color: C.text1 } },
    { text: p.idea, options: { fontSize: 20, color: C.text2, breakLine: true } },
    { text: "For us: ", options: { fontSize: 20, bold: true, color: C.accent2 } },
    { text: p.take, options: { fontSize: 20, color: C.text2 } },
  ];
  s.addText(runs, { x: x + 0.25, y: y + 0.2, w: w - 0.5, h: h - 0.4, valign: "top", margin: 0, paraSpaceAfter: 12, isTextBox: true, objectName: "paper text" });
}

function details(p) {
  return `[${p.n}] ${p.name}. ${p.cite}.\nProblem: ${p.problem}\nMethod: ${p.method}\nKey result: ${p.result}\nGap: ${p.gap}\nFor our project: ${p.us}`;
}

function twoPapers(title, footer, notes, a, b) {
  const s = slide(false, title, footer, notes + "\n\nPaper details (moved off the slide):\n" + details(a) + "\n\n" + details(b));
  const gap = 0.3, w = (CW - gap) / 2, h = 6.7 - TOP;
  paper(s, M, TOP - 0.1, w, h + 0.1, a);
  paper(s, M + w + gap, TOP - 0.1, w, h + 0.1, b);
}

// ---------------------------------------------------------------- 1 cover
section = "Scope";
pres.addSection({ title: section });
{
  const s = pres.addSlide({ masterName: "DARK", sectionTitle: section });
  s.addText("PROJECT D12 · LITERATURE SURVEY", { x: M, y: 0.9, w: CW, h: 0.4, fontSize: 14, bold: true, color: C.accent3, charSpacing: 3, margin: 0, isTextBox: true });
  s.addText("Predictive autoscaling for containerized LLM services: what has been done before", { placeholder: "title", y: 2.0, h: 2.2, fontSize: 44 });
  s.addText("14 papers and 2 industry tools, from classic cloud autoscaling to today’s LLM serving systems, and the gap our project fills.",
            { x: M, y: 4.35, w: 9.5, h: 1.2, fontSize: 20, color: C.accent4, margin: 0, valign: "top", isTextBox: true });
  s.addText([{ text: "Team", options: { bold: true, color: C.accent3, breakLine: true } },
             { text: "Mohammed Mujtabaa (100523733071) · Nanditha Azmera (100523729055) · Mohammed Saad (100523733069)", options: { color: C.background1 } }],
            { x: M, y: 5.65, w: CW, h: 0.9, fontSize: 16, margin: 0, valign: "top", paraSpaceAfter: 4, isTextBox: true });
  s.addText("Centre of Excellence in Artificial Intelligence and Machine Learning, University College of Engineering, Osmania University (UCEOU)", { placeholder: "body" });
  s.addNotes("What to say: This is our literature survey for project D12. Before building anything we looked at what others have done on autoscaling, which means automatically changing the number of servers to match the traffic. We read work from three worlds: classic cloud autoscaling, machine-learning model serving, and the newest systems for serving large language models. At the end we show what is missing, and how our project fills that gap.\n\nLikely question: Why only 14 papers? Answer: We picked the papers that are most cited or most directly related to our problem in each area, rather than listing everything. Each one changed a decision in our design.");
}

// ---------------------------------------------------------------- 2 how papers were picked
{
  const s = slide(false, "How we picked the papers: eight areas our problem touches", "Numbers in brackets point to the reference list at the end",
    "What to say: Our problem sits where several research areas meet, so we searched each one. Classic autoscaling and its surveys tell us the main families of methods. Reactive versus predictive is the central choice: react to the load you see, or forecast the load that is coming. Workload forecasting tells us how to predict. Machine-learning inference serving and LLM serving tell us what is special about model servers. Cold starts are why reacting is too late: a new server takes time to start. Quantile forecasting is the statistics behind our safety margin. And workload traces: we needed real traffic to test on, which is BurstGPT.\n\nLikely question: How did you search? Answer: We started from the problem statement's keywords (predictive autoscaling, Kubernetes, HPA, KEDA, LLM serving, cold start), followed the references of the strongest papers, and kept papers from top venues such as OSDI, SOSP, USENIX ATC, EuroSys and SoCC.\n\nThe eight areas in one line each: Classic cloud autoscaling: how clouds add and remove machines [1], [3], [4]. Reactive vs predictive: act on today's load, or on a forecast? [1], [2], [15], [16]. Workload forecasting: predicting future traffic from past traffic [2], [5], [6]. ML inference serving: serving trained models at low cost and latency [7], [8]. LLM serving systems: what makes chatbot servers different [9], [11]. Cold starts: a new server needs time before it can help [4], [6], [10]. Quantile forecasting: forecasts with a chosen safety margin [13], [14]. Real workload traces: testing on real traffic, not made-up traffic [6], [12].");
  const areas = [
    ["Classic cloud autoscaling", "[1], [3], [4]"],
    ["Reactive vs predictive", "[1], [2], [15], [16]"],
    ["Workload forecasting", "[2], [5], [6]"],
    ["ML inference serving", "[7], [8]"],
    ["LLM serving systems", "[9], [11]"],
    ["Cold starts", "[4], [6], [10]"],
    ["Quantile forecasting", "[13], [14]"],
    ["Real workload traces", "[6], [12]"],
  ];
  const gap = 0.25, w = (CW - 3 * gap) / 4, h = 2.3;
  areas.forEach(([head, body], i) => card(s, M + (i % 4) * (w + gap), TOP + Math.floor(i / 4) * (h + gap), w, h,
                                           { kicker: String(i + 1).padStart(2, "0"), head, headSize: 22, body: "Papers " + body, bodySize: 20 }));
}

// ---------------------------------------------------------------- 3 industry baselines
section = "Industry baselines";
pres.addSection({ title: section });
{
  const s = slide(false, "The tools in use today both react to the load they see now", "Kubernetes documentation [15] and KEDA documentation [16]",
    "What to say: These are the two autoscalers almost everyone uses on Kubernetes, so they are our baselines. The Horizontal Pod Autoscaler, HPA, checks a metric such as CPU every 15 seconds and computes the number of copies as current copies times current metric divided by target. KEDA, event-driven autoscaling, does the same but can scale on any outside signal, such as the number of requests waiting, and can even scale to zero. Both look only at the present. Neither knows that a new model server takes about a minute to start, so during a traffic surge they are always late by that minute. That is the gap our controller targets.\n\nLikely question: Can't you just lower the HPA target to keep spare servers? Answer: Yes, and we test exactly that: we sweep each baseline's target setting, and compare all of them at equal latency. Spare servers fix the latency but cost money all the time.\n\nFull card text: HPA: wanted copies = copies now × (metric now ÷ target). After load drops it waits 5 minutes (300 s) before removing copies. A busy and an overloaded server both show 100% CPU, so CPU hides how much work is waiting. KEDA: event-driven; scales on queue length, request counts or any Prometheus query, and can scale to zero. It feeds the HPA underneath, so it shares the same rule: it sizes the fleet for the load now. What both miss: a new LLM server needs tens of seconds to minutes to load its model. A tool that reacts to the load now is always that much late during a surge.");
  const items = [
    { kicker: "KUBERNETES HPA [15]", head: "CPU or memory, every 15 s", body: "Copies = copies now × metric ÷ target. Waits 5 min to remove." },
    { kicker: "KEDA [16]", head: "Any outside signal", body: "Queue length or any Prometheus query; scales to zero." },
    { kicker: "WHAT BOTH MISS", head: "The startup delay", body: "LLM servers take tens of seconds to minutes to load. Reacting is always that late.", dark: true },
  ];
  const gap = 0.25, w = (CW - 2 * gap) / 3;
  items.forEach((it, i) => card(s, M + i * (w + gap), TOP, w, 4.4, it));
}

// ---------------------------------------------------------------- 4-10 papers
section = "Papers";
pres.addSection({ title: section });
twoPapers("Foundations: the map of autoscaling methods, and the first forecasting autoscalers",
  "Papers [1] and [2]",
  "What to say: Paper 1 is the standard survey of cloud autoscaling. It sorts methods into five families: simple threshold rules, reinforcement learning, queuing theory, control theory and time-series analysis. In that language, Kubernetes' HPA and KEDA are threshold rules, and our controller is time-series forecasting plus a rule. Paper 2 is one of the early predictive autoscalers. It forecasts the number of users with a time-series model and plans resources ahead of time with a look-ahead controller, tested on the 1998 World Cup website traffic. It is the same basic idea as ours. What it lacks for our problem: web traffic with daily patterns rather than bursty chatbot traffic, a single forecast number with no safety margin, and no notion of request size.\n\nLikely question: If predictive autoscaling is from 2011, what is new in your work? Answer: Three things: LLM requests differ hugely in size so we forecast with request lengths; we forecast a chosen percentile, not an average, which gives a tunable safety margin; and we compare against today's Kubernetes tools at equal latency on real bursty LLM traffic.",
  { n: 1, venue: "Journal of Grid Computing, 2014", idea: "Five families of autoscalers, from threshold rules to forecasting.", take: "HPA and KEDA are threshold rules; ours forecasts.", name: "Review of auto-scaling techniques",
    cite: "T. Lorido-Botran, J. Miguel-Alonso, J. A. Lozano. Journal of Grid Computing, 2014",
    problem: "Cloud applications’ load changes all the time. Which autoscaling methods exist, and how do they compare?",
    method: "Reviews published autoscalers and sorts them into five families: threshold rules, reinforcement learning, queuing theory, control theory, time-series analysis.",
    result: "Simple threshold rules are the most widely used because they are easy to set up; forecasting-based methods are the way to act before load arrives.",
    gap: "General web applications, written before containers and LLM services.",
    us: "Gives us the vocabulary: HPA and KEDA are threshold rules; our controller is time-series forecasting followed by a rule." },
  { n: 2, venue: "IEEE CLOUD, 2011", idea: "ARMA forecast of users, then look-ahead planning.", take: "We add a quantile margin and request lengths.", name: "Predictive autoscaling with workload forecasting",
    cite: "N. Roy, A. Dubey, A. Gokhale. IEEE CLOUD, 2011",
    problem: "Adding machines only after load rises is late, and keeping too many machines wastes money.",
    method: "Forecasts the number of users with a time-series model (ARMA) and plans machines ahead of time with a look-ahead (model-predictive) controller.",
    result: "On the 1998 World Cup website traffic, forecasting let the system scale ahead of demand while using resources efficiently.",
    gap: "Smooth web traffic with daily patterns; one forecast number with no safety margin; request size is ignored.",
    us: "Same idea of forecast-then-provision. We add a chosen safety margin (quantile) and request lengths, on bursty LLM traffic." });

twoPapers("Classic systems: padding the forecast, and respecting setup time",
  "Papers [3] and [4]",
  "What to say: Paper 3, CloudScale, predicts each application's demand online and adds padding on top of the prediction, to cover bursts and its own past errors. That padding idea is close to ours: we get the margin from a quantile forecast instead of a hand-made padding rule. Paper 4, AutoScale, studies servers that take a long time to set up. Its key points are that turning servers off too quickly is costly when setup is slow, so it waits before removing them, and that request rate alone is not a good guide because requests differ in size. Both points carry straight over to LLM servers, which have long startups and very different request sizes.\n\nLikely question: AutoScale is reactive. Why not just copy it? Answer: Its waiting-before-removal idea is in our controller too, as a 60-second scale-down delay. But being reactive, it still adds servers late during a surge; with a one-minute startup that is exactly where LLM services lose latency.",
  { n: 3, venue: "ACM SoCC, 2011", idea: "Predicts demand online and pads it for bursts.", take: "We pad too, but with a quantile.", name: "CloudScale",
    cite: "Z. Shen, S. Subbiah, X. Gu, J. Wilkes. ACM SoCC, 2011",
    problem: "Size the CPU and memory of many applications sharing machines, without knowing the applications in advance.",
    method: "Predicts each application’s demand online and adds padding above the prediction to cover bursts and past prediction errors.",
    result: "Met service-level targets more often than other methods, at low resource cost and under 2% CPU overhead.",
    gap: "Resizes a single machine (vertical scaling); does not add copies or plan for startup delay.",
    us: "Padding a forecast is our idea too; we choose the margin with a quantile instead of a hand-set rule." },
  { n: 4, venue: "ACM Trans. Computer Systems, 2012", idea: "Slow setup: keep spare servers, wait before switching off.", take: "Still reactive. Its wait is our 60 s scale-down delay.", name: "AutoScale",
    cite: "A. Gandhi, M. Harchol-Balter, R. Raghunathan, M. A. Kozuch. ACM Trans. Computer Systems, 2012",
    problem: "Servers take a long time to set up and load is unpredictable. How many should be kept on?",
    method: "Keeps spare capacity for bursts, waits before turning idle servers off, and judges capacity per server, not from request rate alone.",
    result: "Greatly reduced the servers needed while meeting response-time targets, on a 38-server multi-tier testbed.",
    gap: "Reactive: it still adds servers only after load arrives. Web requests, not model inference.",
    us: "Two of our ingredients: setup time matters, and request size matters. Our 60 s scale-down delay plays the role of its wait." });

twoPapers("At scale: learning from history to scale ahead and avoid cold starts",
  "Papers [5] and [6]",
  "What to say: Paper 5 is Google's Autopilot. Users at Google used to set resource limits by hand and set them badly. Autopilot sets them automatically from each job's past usage, both the size of each task and the number of tasks. It halved the wasted slack, from 46 to 23 percent, and cut severe out-of-memory problems ten times. It works on a scale of hours, not the one-minute surges of a chatbot. Paper 6 is the closest in spirit to ours. Microsoft studied Azure Functions, where the first call after an idle period waits for a cold start. They learn each function's pattern of idle times and use it to start the function just before it is needed and to stop keeping it warm when it is not. Against a fixed 10-minute keep-alive, cold starts at the 75th percentile fell from about 50 percent to about 15 percent, with 16 percent less memory.\n\nLikely question: Why not use their histogram method directly? Answer: It predicts when one function will next be called. We need how much load is coming, to choose how many copies of a large model to run, and that load depends on request lengths.",
  { n: 5, venue: "EuroSys, 2020", idea: "Sets limits from past usage; wasted slack 46% → 23%.", take: "Works over hours; we target minute-long bursts.", name: "Autopilot (Google)",
    cite: "K. Rzadca, P. Findeisen, J. Swiderski, et al. EuroSys, 2020",
    problem: "Users set too much or too little CPU and memory for their jobs: waste, or jobs killed for lack of memory.",
    method: "Sets limits (vertical) and number of tasks (horizontal) automatically from each job’s past usage, with statistics over moving windows and a machine-learning recommender.",
    result: "Wasted slack fell from 46% to 23%; ten times fewer jobs badly hit by out-of-memory kills.",
    gap: "Follows usage over hours; not built for minute-long bursts or slow-starting model servers.",
    us: "Shows automatic, history-based scaling beats manual settings at scale. We work on the short horizon it does not." },
  { n: 6, venue: "USENIX ATC, 2020", idea: "Learns idle times to pre-warm functions before calls.", take: "Closest idea, but for small functions, not large models.", name: "Serverless in the Wild",
    cite: "M. Shahrad, R. Fonseca, Í. Goiri, et al. USENIX ATC, 2020",
    problem: "Serverless functions suffer cold starts (the first call waits for startup), but keeping them warm wastes memory.",
    method: "Characterizes the real Azure Functions workload; a hybrid histogram policy learns each function’s idle times to pre-warm and keep alive.",
    result: "Against a fixed 10-minute keep-alive: cold starts (75th percentile of apps) from 50.3% to about 15%, with 15.6% less memory.",
    gap: "Small functions with one instance each, not many copies of a large model.",
    us: "The closest idea: learn the traffic pattern to start capacity before it is needed. Also a model for releasing a real trace." });

twoPapers("Model serving: predictive scaling pays off, and serving goals matter",
  "Papers [7] and [8]",
  "What to say: Paper 7, MArk, serves machine-learning models in the cloud. It scales instances using a prediction of the request rate instead of waiting for feedback, and sends spikes it could not predict to serverless functions while new instances start. Against Amazon SageMaker it cut cost by up to 7.8 times with equal or better latency. That is strong evidence that predictive scaling pays off for model serving. But its models do a fixed amount of work per request; LLM requests do not. Paper 8, INFaaS, lets developers state latency, accuracy and cost goals, and the system picks model versions and hardware and scales them. It is relevant to the vision-model part of our title: it was built for image models and shows serving goals can drive the system.\n\nLikely question: Your title says LLM and vision models. Did you do vision? Answer: Our experiments are on an LLM service. The controller only needs request counts and sizes, so it would work for a vision service; the length features are LLM-specific. Papers like MArk and INFaaS cover image models.",
  { n: 7, venue: "USENIX ATC, 2019", idea: "Scales on a request-rate forecast; up to 7.8× cheaper.", take: "Ignores request size; we add lengths.", name: "MArk",
    cite: "C. Zhang, M. Yu, W. Wang, F. Yan. USENIX ATC, 2019",
    problem: "Serve machine-learning model inference in the cloud cheaply while meeting latency targets.",
    method: "Batches requests, scales instances from a forecast of the request rate (predictive, not feedback), and sends unpredicted spikes to serverless functions.",
    result: "Up to 7.8× lower cost than Amazon SageMaker with equal or better latency.",
    gap: "Models with a fixed amount of work per request; request size is not part of the forecast.",
    us: "Confirms predictive beats reactive for model serving. LLM requests vary widely in size, so we add length features." },
  { n: 8, venue: "USENIX ATC, 2021", idea: "Users state goals; the system picks models and hardware.", take: "Covers vision models; no forecast ahead of startup.", name: "INFaaS",
    cite: "F. Romero, Q. Li, N. J. Yadwadkar, C. Kozyrakis. USENIX ATC, 2021",
    problem: "Developers must choose model versions, hardware and scaling by hand.",
    method: "Model-less serving: users state latency, accuracy and cost goals; the system picks model versions and hardware and scales them.",
    result: "On AWS, against earlier serving systems: 1.3× throughput, 1.6× fewer latency misses, cost up to 21.6× lower (8.5× on average).",
    gap: "Focuses on choosing model versions; does not forecast load ahead of server startup.",
    us: "Covers image (vision) models and goal-driven serving. We take the latency goal (SLO) as the yardstick for every comparison." });

twoPapers("LLM serving: fast servers, and faster starts",
  "Papers [9] and [10]",
  "What to say: Paper 9 is vLLM, the most widely used open-source LLM server. Each running request needs memory, the KV cache, that grows with its length. vLLM stores that memory in small pages, like an operating system does, so many more requests fit at once: two to four times the throughput at the same latency. It makes one server faster but does not decide how many servers to run. It also shows why request length matters: length decides memory and work. Paper 10, ServerlessLLM, attacks the startup delay directly, loading model weights from a fast tier of memory or disk and moving running requests between servers. It cut latency 10 to 200 times compared with other serverless systems. That makes startup shorter, but not zero.\n\nLikely question: If ServerlessLLM makes startup fast, is prediction still needed? Answer: Less, but yes while startup is above zero. We tested this: with a 10 s startup the saving from prediction is smaller, with 120 s it is larger (28%). The two approaches combine.",
  { n: 9, venue: "ACM SOSP, 2023", idea: "Paged KV cache: 2–4× higher throughput.", take: "Faster servers, not how many. Length drives work.", name: "vLLM (PagedAttention)",
    cite: "W. Kwon, Z. Li, S. Zhuang, et al. ACM SOSP, 2023",
    problem: "LLM servers waste GPU memory on each request’s KV cache, which grows with its length, so few requests run at once.",
    method: "PagedAttention: keeps the KV cache in small blocks, like the pages of an operating system’s virtual memory.",
    result: "2–4× higher throughput than earlier LLM servers at the same latency.",
    gap: "Makes one server faster; does not decide how many servers to run.",
    us: "The capacity per server that an autoscaler multiplies. It shows length drives work, which is why we use length features." },
  { n: 10, venue: "USENIX OSDI, 2024", idea: "Fast loading of model weights: 10–200× lower latency.", take: "Shortens startup; we hide what remains.", name: "ServerlessLLM",
    cite: "Y. Fu, L. Xue, Y. Huang, et al. USENIX OSDI, 2024",
    problem: "Starting an LLM server is slow because the model’s weights take long to load (a cold start).",
    method: "Fast loading of model checkpoints from GPU memory, host memory or SSD; live migration of running requests; placing models where loading is fastest.",
    result: "10–200× lower latency than state-of-the-art serverless systems on several LLM workloads.",
    gap: "Shortens startup but cannot remove it; scaling still starts after demand appears.",
    us: "Complementary: it shortens startup, we hide what remains. Our 10 / 50 / 120 s test shows how the saving depends on startup." });

twoPapers("LLM load balancing, and the real traffic we test on",
  "Papers [11] and [12]",
  "What to say: Paper 11, Llumnix from Alibaba, deals with the fact that LLM requests differ a lot in length and memory, so servers become unevenly loaded. It moves running requests between servers, without losing their progress, to balance load and to support scaling. It reports 36 percent cost savings at similar tail latency, which is the same kind of goal we have, cost at equal latency, but it decides from the current load. Paper 12 is BurstGPT, the dataset we use. Before it, LLM serving research mostly used made-up traffic, such as random arrivals at a steady rate. BurstGPT released over 10 million real request records from Azure OpenAI GPT services over 213 days, with the time, the model, and the request and response lengths. It shows real traffic is bursty and that the burstiness itself changes during the day.\n\nLikely question: Is BurstGPT really production traffic? Answer: Yes, it is recorded from a regional Azure OpenAI GPT service, published at KDD 2025. It has timestamps and token counts but no request text, which is all an autoscaler needs.",
  { n: 11, venue: "USENIX OSDI, 2024", idea: "Moves running requests to balance load; 36% cost savings.", take: "No forecast. Same goal: cost at equal latency.", name: "Llumnix",
    cite: "B. Sun, Z. Huang, H. Zhao, et al. USENIX OSDI, 2024",
    problem: "LLM requests differ a lot in length and memory, so load across servers becomes uneven.",
    method: "Moves running requests between servers with live migration of their memory, for load balancing, priorities and scaling.",
    result: "High-priority requests 1.5× faster; 36% cost savings at similar tail latency.",
    gap: "Decides from the load now; no forecast of the minute ahead.",
    us: "Same goal as ours (cost at equal latency); we act earlier with a forecast. The two could be combined." },
  { n: 12, venue: "ACM KDD, 2025", idea: "10.31 million real Azure OpenAI GPT requests, 213 days.", take: "Our traffic: train on days 0–39, test on 47–60.", name: "BurstGPT",
    cite: "Y. Wang, Y. Chen, Z. Li, et al. ACM KDD, 2025",
    problem: "LLM serving research used made-up traffic (e.g. steady random arrivals) that does not look like real use.",
    method: "Releases 10.31 million real request records from Azure OpenAI GPT services over 213 days: time, model, request and response tokens.",
    result: "Real LLM traffic is bursty, and its burstiness changes during the day; longer responses mean more load.",
    gap: "A dataset and an analysis, not an autoscaler.",
    us: "Our traffic. We train on days 0–39, test on days 47–60 the model never saw, then on two later files." });

twoPapers("The methods inside our forecaster",
  "Papers [13] and [14]",
  "What to say: These two are not about autoscaling; they are the methods our forecaster is built on. Paper 13 founded quantile regression. Normal regression predicts the average. Quantile regression predicts a chosen percentile, for example a value the truth stays under 90 percent of the time. It does this with a loss that punishes under-prediction more than over-prediction. For an autoscaler that is exactly the safety margin we want, and the percentile becomes a knob between cost and latency. Paper 14, LightGBM, made gradient-boosted trees fast by grouping values into histograms. scikit-learn's HistGradientBoostingRegressor, which we use, is built on the same histogram idea and supports the quantile loss.\n\nLikely question: Why trees and not a neural network such as an LSTM? Answer: Our features are a few dozen numbers per moment, which trees handle well; they train in about 90 seconds on a laptop, need no GPU, support the quantile loss directly, and are easy to check. A neural network would add cost without a clear reason on this data.",
  { n: 13, venue: "Econometrica, 1978", idea: "A loss that learns a chosen percentile.", take: "Our 0.9 quantile is the safety margin.", name: "Quantile regression",
    cite: "R. Koenker, G. Bassett Jr. Econometrica, 1978",
    problem: "Ordinary regression predicts the average. Sometimes we need a high percentile instead.",
    method: "A loss that punishes under-prediction more than over-prediction, in the ratio q : (1 − q), so the model learns the q-th percentile.",
    result: "Founded quantile regression, now a standard statistical tool.",
    gap: "Linear models only; no notion of time series or scaling.",
    us: "Our forecaster’s loss. The 0.9 quantile means “high enough 90% of the time”: the safety margin and the cost–latency knob." },
  { n: 14, venue: "NeurIPS, 2017", idea: "Histogram-based trees: up to 20× faster training.", take: "Same idea as our scikit-learn model.", name: "LightGBM",
    cite: "G. Ke, Q. Meng, T. Finley, et al. NeurIPS, 2017",
    problem: "Gradient-boosted trees are accurate but slow to train on large data.",
    method: "Groups feature values into histograms to find splits fast, plus two sampling tricks to skip unneeded work.",
    result: "Training up to 20× faster than conventional gradient boosting with almost the same accuracy.",
    gap: "A general machine-learning tool, not a forecaster for scaling.",
    us: "Our model (scikit-learn’s HistGradientBoostingRegressor) uses the same histogram idea; it retrains in about 90 s on a laptop." });

// ---------------------------------------------------------------- comparison (2 slides)
section = "Gap";
pres.addSection({ title: section });
{
  const Y = "Yes", N = "No", D = "—";
  const head = ["Work", "Scales on", "Built for LLMs", "Plans for startup delay", "Uses request lengths", "Forecast with chosen margin"];
  const part1 = [
    ["Roy et al. [2]", "forecast", N, D, N, N],
    ["AutoScale [4]", "load now", N, Y, "partly", "fixed spare"],
    ["Autopilot [5]", "past usage", N, D, N, "partly"],
    ["Serverless in the Wild [6]", "learned pattern", N, Y, N, "partly"],
    ["MArk [7]", "forecast", N, "partly", N, D],
  ];
  const part2 = [
    ["ServerlessLLM [10]", "demand now", Y, "shortens it", N, N],
    ["Llumnix [11]", "load now", Y, D, "partly", N],
    ["Kubernetes HPA [15]", "load now", N, N, N, N],
    ["KEDA [16]", "load now", N, N, N, N],
    ["Our project", "forecast, 60 s ahead", Y, Y, "Yes (prompt + output)", "Yes (quantile)"],
  ];
  const ink = THEME.colors.dk1;
  const NOTES = "What to say: This table puts the most relevant works side by side on five questions. Does it scale on a forecast or on the load now? Is it built for LLMs? Does it plan for startup delay? Does it use request lengths? And does its forecast have a chosen safety margin? Each earlier work does some of these. HPA and KEDA, the tools in use today, do none: they react to the load now. Our project is the last row.\n\nLikely question: Llumnix and ServerlessLLM are LLM systems. Why aren't they enough? Answer: ServerlessLLM makes startup shorter, and Llumnix balances load, but both act on the demand they see now. Neither forecasts the next minute. Our approach can be combined with either.";
  [[part1, "Side by side (1 of 2): earlier autoscalers each do part of it"],
   [part2, "Side by side (2 of 2): LLM systems and today’s tools, against ours"]].forEach(([body, title], k) => {
    const s = slide(false, title, "Yes / no as stated in each paper; “partly” where it does a related thing; “—” where it is not the paper’s focus",
                    k === 0 ? NOTES : "Second half of the same table. Our project is the last row, the only one with a Yes in every column.");
    const rows = [head, ...body];
    const data = rows.map((r, i) => r.map((text, j) => {
      const ours = text === "Our project" || (k === 1 && i === rows.length - 1);
      return { text, options: { bold: i === 0 || ours, color: ours ? THEME.colors.lt1 : ink, align: j === 0 ? "left" : "center",
                                fill: { color: i === 0 ? THEME.colors.lt2 : ours ? THEME.colors.accent1 : "FFFFFF" } } };
    }));
    s.addTable(data, { x: M, y: TOP, w: CW, colW: [3.0, 2.2, 1.6, 1.7, 1.8, 1.833], fontSize: 18,
                       border: { type: "solid", color: THEME.colors.accent6, pt: 0.75 }, margin: [0.08, 0.1, 0.08, 0.1], valign: "middle" });
  });
}

// ---------------------------------------------------------------- 12 gap -> our project
{
  const s = slide(false, "The gap, and how our project fills it", "What we built is in the project report and the main presentation",
    "What to say: Four gaps came out of the survey, and each one shaped a design decision. One: the tools in use today react to the load now, and a new LLM server needs about a minute to start. So we forecast the busiest point of the next 60 seconds, one startup time ahead. Two: forecasts in earlier autoscalers are single numbers, so their safety margin is hand-tuned. We forecast a percentile, so the margin is a single, understandable knob. Three: classic forecasters count requests, but an LLM request can be a few words or thousands. We add prompt and output lengths as features. Four: earlier work was rarely compared with today's Kubernetes tools on real LLM traffic. We compare with HPA and KEDA, each tuned across its own setting, at equal latency, on 14 unseen days of BurstGPT.\n\nLikely question: What is the single biggest difference from earlier work? Answer: Forecasting the load one startup time ahead with a chosen safety margin, using request lengths, and proving it against today's Kubernetes autoscalers at equal latency on real LLM traffic.\n\nFull wording of the four rows: (1) Tools in use react to the load now [15], [16]; LLM servers take about a minute to start [10] → Forecast the busiest point of the next 60 s (one startup time ahead) and order servers for it. (2) Forecasts are single numbers; the safety margin is set by hand [2], [3] → Forecast a chosen percentile with quantile regression [13]; the percentile is the cost–latency knob. (3) Request counts alone miss request size, which drives an LLM's work [4], [9], [11] → Use prompt and output lengths as forecast features, beside request rate. (4) Few comparisons against today's Kubernetes tools on real, bursty LLM traffic [12] → Compare with HPA and KEDA, each tuned, at equal latency on 14 unseen days of BurstGPT.");
  const rows = [
    ["Tools react to now [15], [16]; startup takes ~1 min [10]", "Forecast the next 60 s; order servers ahead"],
    ["Single-number forecasts, hand-set margin [2], [3]", "Forecast a percentile [13]: one cost–latency knob"],
    ["Counts miss request size [4], [9], [11]", "Add prompt and output lengths"],
    ["Few tests vs Kubernetes tools on real LLM traffic [12]", "Compare with tuned HPA and KEDA at equal latency"],
  ];
  const colW = (CW - 0.6) / 2;
  s.addText("GAP IN EARLIER WORK", { x: M, y: TOP - 0.2, w: colW, h: 0.4, fontSize: 18, bold: true, color: C.text2, margin: 0, isTextBox: true });
  s.addText("WHAT OUR PROJECT DOES", { x: M + colW + 0.6, y: TOP - 0.2, w: colW, h: 0.4, fontSize: 18, bold: true, color: C.accent2, margin: 0, isTextBox: true });
  rows.forEach(([gapText, ours], i) => {
    const y = TOP + 0.3 + i * 1.2, h = 1.05;
    card(s, M, y, colW, h, { body: gapText });
    s.addText("→", { x: M + colW, y, w: 0.6, h, fontSize: 24, bold: true, color: C.accent2, align: "center", valign: "middle", margin: 0, isTextBox: true });
    card(s, M + colW + 0.6, y, colW, h, { body: ours, dark: true });
  });
}

// ---------------------------------------------------------------- 13-14 references
section = "References";
pres.addSection({ title: section });
const REFS = [
  "T. Lorido-Botran, J. Miguel-Alonso, and J. A. Lozano, “A review of auto-scaling techniques for elastic applications in cloud environments,” Journal of Grid Computing, vol. 12, no. 4, pp. 559–592, 2014.",
  "N. Roy, A. Dubey, and A. Gokhale, “Efficient autoscaling in the cloud using predictive models for workload forecasting,” in Proc. IEEE Int. Conf. Cloud Computing (CLOUD), 2011, pp. 500–507.",
  "Z. Shen, S. Subbiah, X. Gu, and J. Wilkes, “CloudScale: Elastic resource scaling for multi-tenant cloud systems,” in Proc. 2nd ACM Symp. Cloud Computing (SoCC), 2011.",
  "A. Gandhi, M. Harchol-Balter, R. Raghunathan, and M. A. Kozuch, “AutoScale: Dynamic, robust capacity management for multi-tier data centers,” ACM Trans. Computer Systems, vol. 30, no. 4, Art. 14, 2012.",
  "K. Rzadca, P. Findeisen, J. Swiderski, P. Zych, P. Broniek, J. Kusmierek, P. Nowak, B. Strack, P. Witusowski, S. Hand, and J. Wilkes, “Autopilot: Workload autoscaling at Google,” in Proc. 15th European Conf. Computer Systems (EuroSys), 2020, Art. 16.",
  "M. Shahrad, R. Fonseca, Í. Goiri, G. Chaudhry, P. Batum, J. Cooke, E. Laureano, C. Tresness, M. Russinovich, and R. Bianchini, “Serverless in the wild: Characterizing and optimizing the serverless workload at a large cloud provider,” in Proc. USENIX ATC, 2020, pp. 205–218.",
  "C. Zhang, M. Yu, W. Wang, and F. Yan, “MArk: Exploiting cloud services for cost-effective, SLO-aware machine learning inference serving,” in Proc. USENIX ATC, 2019, pp. 1049–1062.",
  "F. Romero, Q. Li, N. J. Yadwadkar, and C. Kozyrakis, “INFaaS: Automated model-less inference serving,” in Proc. USENIX ATC, 2021, pp. 397–411.",
  "W. Kwon, Z. Li, S. Zhuang, Y. Sheng, L. Zheng, C. H. Yu, J. E. Gonzalez, H. Zhang, and I. Stoica, “Efficient memory management for large language model serving with PagedAttention,” in Proc. 29th ACM SOSP, 2023, pp. 611–626.",
  "Y. Fu, L. Xue, Y. Huang, A.-O. Brabete, D. Ustiugov, Y. Patel, and L. Mai, “ServerlessLLM: Low-latency serverless inference for large language models,” in Proc. 18th USENIX OSDI, 2024, pp. 135–153.",
  "B. Sun, Z. Huang, H. Zhao, W. Xiao, X. Zhang, Y. Li, and W. Lin, “Llumnix: Dynamic scheduling for large language model serving,” in Proc. 18th USENIX OSDI, 2024, pp. 173–191.",
  "Y. Wang, Y. Chen, Z. Li, X. Kang, Y. Fang, Y. Zhou, Y. Zheng, Z. Tang, X. He, R. Guo, X. Wang, Q. Wang, A. C. Zhou, and X. Chu, “BurstGPT: A real-world workload dataset to optimize LLM serving systems,” in Proc. 31st ACM SIGKDD Conf. Knowledge Discovery and Data Mining (KDD), 2025.",
  "R. Koenker and G. Bassett Jr., “Regression quantiles,” Econometrica, vol. 46, no. 1, pp. 33–50, 1978.",
  "G. Ke, Q. Meng, T. Finley, T. Wang, W. Chen, W. Ma, Q. Ye, and T.-Y. Liu, “LightGBM: A highly efficient gradient boosting decision tree,” in Advances in Neural Information Processing Systems 30 (NIPS), 2017, pp. 3146–3154.",
  "The Kubernetes Authors, “Horizontal Pod Autoscaling,” Kubernetes documentation. https://kubernetes.io/docs/concepts/workloads/autoscale/horizontal-pod-autoscale/",
  "KEDA Authors (CNCF), “KEDA: Kubernetes Event-driven Autoscaling,” documentation. https://keda.sh/docs/",
];
[[0, 6], [6, 11], [11, 16]].forEach(([a, b], k) => {
  const s = slide(false, `References (${k + 1} of 3)`, "IEEE style", k === 0
    ? "The full references, in IEEE style, numbered as they appear in the slides. If asked for a paper, give its number and venue.\n\nLikely question: Which paper influenced you the most? Answer: Serverless in the Wild [6] for the idea of learning the traffic pattern to start capacity before it is needed, and BurstGPT [12] because it gave us real LLM traffic to test on."
    : k === 1 ? "References 7 to 11: model serving and LLM serving systems."
    : "The last part of the reference list, including the Kubernetes and KEDA documentation for our two baselines.\n\nLikely question: Are these all peer-reviewed? Answer: References 1 to 14 are peer-reviewed journal or conference papers; 15 and 16 are the official documentation of the two tools we compare against.");
  s.addText(REFS.slice(a, b).map((r, i) => ({ text: `[${a + i + 1}]  ${r}`, options: { breakLine: i < b - a - 1 } })),
            { x: M, y: TOP - 0.15, w: CW, h: 5.15, fontSize: 14, color: C.text2, valign: "top", margin: 0, paraSpaceAfter: 10, isTextBox: true });
});

(async () => {
  await pres.writeFile({ fileName: OUT });
  await applyTheme(OUT, THEME);
  console.log("written " + OUT);
})();
