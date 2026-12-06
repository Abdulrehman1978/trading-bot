const get = id => document.getElementById(id);
const clock = new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", timeStyle: "medium" });
const stamp = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
});
const shortTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", hour: "2-digit", minute: "2-digit",
});
const outcomes = { hold: "Hold", simulated_fill: "Simulated fill", rejected: "Rejected" };
let snapshot = { events: [] };
let metric = "equityUsdc";
let filter = "all";
let rowLimit = 8;
let pending = false;
let controlPending = false;
let controlError = "";
let settingsReady = false;
let settingsWritable = false;
let dirtySettings = false;

const settingsGroups = [
  ["Capital and risk", [
    ["allocationUsdc", "Starting balance", "USDC"],
    ["entryUsdc", "Entry size", "USDC"],
    ["perTradeUsdc", "Per-trade cap", "USDC"],
    ["perAssetUsdc", "SOL exposure cap", "USDC"],
    ["totalExposureUsdc", "Total exposure cap", "USDC"],
    ["dailyTurnoverUsdc", "Daily turnover cap", "USDC"],
    ["dailyLossUsdc", "Daily loss cap", "USDC"],
  ]],
  ["Timing and momentum", [
    ["intervalSeconds", "Quote interval", "seconds"],
    ["lookback", "Momentum lookback", "marks"],
    ["entryBps", "Entry threshold", "bps"],
    ["exitBps", "Exit threshold", "bps"],
    ["maxQuoteAgeMs", "Maximum quote age", "ms"],
    ["maxSampleGapMs", "Maximum sample gap", "ms"],
  ]],
  ["Execution estimates", [
    ["maxSlippageBps", "Slippage limit", "bps"],
    ["maxImpactBps", "Price impact limit", "bps"],
    ["simAdverseBps", "Simulated price haircut", "bps"],
    ["feeAllowanceUsdc", "Fee allowance", "USDC"],
  ]],
];

function units(raw, scale = 6, places = 2) {
  if (raw == null) return "–";
  const value = BigInt(raw);
  const divisor = 10n ** BigInt(scale - places);
  const rounded = ((value < 0n ? -value : value) + divisor / 2n) / divisor;
  const denominator = 10n ** BigInt(places);
  const sign = value < 0n && rounded !== 0n ? "−" : "";
  return sign + (rounded / denominator).toLocaleString("en-US") + "." +
    (rounded % denominator).toString().padStart(places, "0");
}

function put(id, value) {
  get(id).textContent = value;
}

function render() {
  const events = snapshot.events;
  const latest = events.at(-1);
  const mark = events.findLast(event => event.markUsdc !== null);
  const mode = snapshot.mode === "replay" ? "Synthetic replay" : snapshot.mode === "paper" ? "Paper session" : "No ledger";
  put("session", snapshot.paused ? mode + " · Paused" : mode);
  put("cash", units(latest?.cashUsdc));
  put("inventory", units(latest?.solLamports, 9, 4));
  put("turnover", units(latest?.turnoverUsdc));
  put("loss", units(latest?.dailyLossUsdc));
  put("market-price", units(mark?.markUsdc));
  put("market-time", mark ? stamp.format(mark.evaluatedMs - mark.markAgeMs) + " UTC · " +
    mark.markAgeMs + " ms at evaluation" : "No usable quote recorded");
  renderChart();
  renderDecisions();
  renderControls();
}

function renderChart() {
  const events = snapshot.events;
  const showingMark = metric === "markUsdc";
  const title = showingMark ? "Recorded SOL price" : "Account equity";
  const available = events.filter(event => event[metric] !== null);
  const first = available[0];
  const last = available.at(-1);
  put("chart-title", title);
  put("chart-value", units(last?.[metric]));
  if (first && last && available.length > 1) {
    const difference = BigInt(last[metric]) - BigInt(first[metric]);
    const change = units(difference);
    const prefix = difference > 0n && change !== "0.00" ? "+" : "";
    put("chart-change", prefix + change + " USDC from the first point");
  } else {
    put("chart-change", first ? "One recorded observation" : "Waiting for recorded observations");
  }
  get("buy-key").hidden = showingMark || !events.some(event => event.fill && event.side === "buy");
  get("sell-key").hidden = showingMark || !events.some(event => event.fill && event.side === "sell");
  put("chart-window", first && last && first !== last ? stamp.format(first.evaluatedMs) + " – " +
    stamp.format(last.evaluatedMs) + " UTC" : "Decision time, UTC");
  get("history").setAttribute("aria-label", title + " in USDC. " + get("chart-change").textContent);
  drawChart(events, available, showingMark);
}

function drawChart(events, available, showingMark) {
  const canvas = get("history");
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const css = getComputedStyle(canvas);
  const line = css.getPropertyValue("--line");
  const muted = css.getPropertyValue("--muted");
  const accent = css.getPropertyValue("--accent");
  const left = 61;
  const right = width - 11;
  const top = 14;
  const bottom = height - 23;
  ctx.font = "12px " + css.fontFamily;
  ctx.fillStyle = muted;
  ctx.strokeStyle = line;
  if (!available.length) {
    ctx.beginPath();
    ctx.moveTo(left, bottom);
    ctx.lineTo(right, bottom);
    ctx.stroke();
    ctx.textAlign = "center";
    ctx.fillText("No data in this view", width / 2, height / 2);
    return;
  }
  const numbers = available.map(event => Number(event[metric]) / 1e6);
  const minimum = Math.min(...numbers);
  const maximum = Math.max(...numbers);
  const range = Math.max(0.02, maximum - minimum);
  const targetStep = range / 4;
  const magnitude = 10 ** Math.floor(Math.log10(targetStep));
  const step = Math.max(0.01, [1, 2, 2.5, 5, 10].find(factor => factor * magnitude >= targetStep) * magnitude);
  const low = Math.max(0, Math.floor((minimum - range * 0.05) / step) * step);
  const high = Math.max(low + 2 * step, Math.ceil((maximum + range * 0.05) / step) * step);
  const gridCount = Math.round((high - low) / step);
  const start = events[0].evaluatedMs;
  const end = events.at(-1).evaluatedMs;
  const x = event => start === end ? (left + right) / 2 : left + (event.evaluatedMs - start) / (end - start) * (right - left);
  const y = event => bottom - (Number(event[metric]) / 1e6 - low) / (high - low) * (bottom - top);
  ctx.textAlign = "right";
  for (let i = 0; i <= gridCount; i++) {
    const row = top + (bottom - top) * i / gridCount;
    ctx.fillText((high - step * i).toFixed(2), left - 9, row + 4);
    ctx.beginPath();
    ctx.moveTo(left, row);
    ctx.lineTo(right, row);
    ctx.stroke();
  }
  ctx.textAlign = start === end ? "center" : "left";
  ctx.fillText(shortTime.format(start), start === end ? (left + right) / 2 : left, height - 5);
  if (start !== end) {
    ctx.textAlign = "right";
    ctx.fillText(shortTime.format(end) + " UTC", right, height - 5);
  }

  ctx.strokeStyle = accent;
  ctx.lineWidth = 2;
  ctx.lineJoin = "round";
  ctx.beginPath();
  let joined = false;
  for (const event of events) {
    if (event[metric] === null) {
      joined = false;
      continue;
    }
    if (joined) ctx.lineTo(x(event), y(event));
    else ctx.moveTo(x(event), y(event));
    joined = true;
  }
  ctx.stroke();
  for (const event of available) {
    if (available.length > 1 && (showingMark || !event.fill)) continue;
    ctx.beginPath();
    ctx.arc(x(event), y(event), 4, 0, Math.PI * 2);
    ctx.fillStyle = event.side === "sell" ? css.getPropertyValue("--surface") : accent;
    ctx.fill();
    ctx.stroke();
  }
}

function cell(row, value, className = "") {
  const el = row.insertCell();
  el.className = className;
  el.textContent = value;
  return el;
}

function renderDecisions() {
  const events = snapshot.events;
  const filtered = events.filter(event => filter === "all" || event.status === filter).reverse();
  const shown = filtered.slice(0, rowLimit);
  const body = get("decision-rows");
  body.replaceChildren();
  for (const event of shown) {
    const row = body.insertRow();
    cell(row, stamp.format(event.evaluatedMs));
    const trade = event.side === "buy" ? "Buy" : event.side === "sell" ? "Sell" : "";
    const label = document.createElement("span");
    label.className = "decision-name " + event.status;
    label.textContent = event.fill && trade ? trade + " fill" : outcomes[event.status];
    cell(row, "").append(label);
    let detail = event.reason ? event.reason.replaceAll("_", " ") : "No signal";
    if (event.fill) {
      const fill = event.fill;
      detail = trade === "Buy"
        ? units(fill.inputUnits) + " USDC → " + units(fill.outputUnits, 9, 4) + " SOL"
        : units(fill.inputUnits, 9, 4) + " SOL → " + units(fill.outputUnits) + " USDC";
    }
    cell(row, detail, "decision-details");
    cell(row, units(event.equityUsdc), "number");
  }
  if (!shown.length) {
    cell(body.insertRow(), events.length ? "No decisions match this filter." : "No decisions recorded.", "muted").colSpan = 4;
  }
  put("decision-count", filtered.length + (filtered.length === 1 ? " decision" : " decisions") +
    (snapshot.truncated ? " in the latest " + events.length : ""));
  get("more").hidden = shown.length >= filtered.length;
}

async function refresh() {
  if (pending) return;
  pending = true;
  get("refresh").disabled = true;
  const notice = get("notice");
  try {
    snapshot = await api("/api/dashboard");
    render();
    put("updated", "Read at " + clock.format(Date.now()) + " UTC");
    notice.hidden = Boolean(snapshot.mode);
    if (!notice.hidden) notice.textContent = "Start a paper run or open a replay ledger to see decisions here.";
  } catch {
    notice.hidden = false;
    notice.textContent = snapshot.events.length ? "Ledger unavailable. Showing the last successful read." :
      "Ledger unavailable. Check that the selected file is a readable paper or replay ledger.";
  } finally {
    pending = false;
    get("refresh").disabled = false;
  }
}

async function api(path, data) {
  const csv = data instanceof File;
  const options = data === undefined ? { cache: "no-store" } : {
    method: "POST",
    headers: { "Content-Type": csv ? "text/csv" : "application/json" },
    body: csv ? data : JSON.stringify(data),
  };
  const response = await fetch(path, options);
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "Local dashboard request failed.");
  return body;
}

function renderControls() {
  const control = snapshot.control;
  const state = control?.state;
  const active = ["running", "paused", "stopping"].includes(state);
  const disabled = !control || control.readOnly || controlPending;
  const status = control?.readOnly ? "Replay" : {
    stopped: "Stopped", running: "Running", paused: "Paused", stopping: "Stopping", error: "Stopped",
  }[state] || "Connecting";
  const detail = controlError || control?.error || (control?.readOnly ? "Synthetic replay ledger" :
    control?.filePaused ? "Paused by the local PAUSE file." :
    dirtySettings ? "Save your settings before starting." : control?.filename || "");
  const statusLabel = get("run-state");
  statusLabel.dataset.state = controlError ? "error" : state || "";
  statusLabel.textContent = status;
  put("run-detail", detail);
  get("start-paper").disabled = disabled || active || dirtySettings;
  get("pause-paper").disabled = disabled || !active || state === "stopping" ||
    (control.filePaused && !control.pausedInPanel);
  get("pause-paper").textContent = control?.pausedInPanel ? "Resume" : "Pause";
  get("stop-paper").disabled = disabled || !active || state === "stopping";
  get("settings-fields").disabled = disabled || active || !settingsReady || !settingsWritable;
  get("save-settings").disabled = get("settings-fields").disabled || !dirtySettings;
}

async function act(action) {
  if (controlPending) return;
  controlPending = true;
  controlError = "";
  renderControls();
  try {
    snapshot.control = await api("/api/control", { action });
  } catch (error) {
    controlError = error.message;
  } finally {
    controlPending = false;
    renderControls();
    refresh();
  }
}

function settingsMessage(message) {
  const label = get("settings-message");
  label.hidden = !message;
  label.textContent = message;
}

function settingsValue(amount, unit) {
  if (unit !== "USDC") return amount;
  const digits = amount.padStart(7, "0");
  const fraction = digits.slice(-6).replace(/0+$/, "");
  return digits.slice(0, -6) + (fraction ? "." + fraction : "");
}

function wireSetting(input) {
  const text = input.value.trim();
  if (input.dataset.unit !== "USDC" && /^\d{1,19}$/.test(text)) return BigInt(text).toString();
  const match = input.dataset.unit === "USDC" && /^(\d{1,19})(?:\.(\d{1,6}))?$/.exec(text);
  if (match) return (BigInt(match[1]) * 1000000n + BigInt((match[2] || "").padEnd(6, "0"))).toString();
  throw new Error("Check the value for " + input.labels[0].textContent + ".");
}

function renderSettings(payload) {
  const container = get("settings-fields");
  container.replaceChildren();
  for (const [heading, fields] of settingsGroups) {
    const panel = document.createElement("section");
    panel.className = "panel setting-group";
    const title = document.createElement("h2");
    title.textContent = heading;
    panel.append(title);
    const items = document.createElement("div");
    items.className = "setting-items";
    for (const [name, title, unit] of fields) {
      const label = document.createElement("label");
      label.className = "setting-item";
      const input = document.createElement("input");
      input.name = name;
      input.type = "text";
      input.inputMode = unit === "USDC" ? "decimal" : "numeric";
      input.dataset.unit = unit;
      input.maxLength = unit === "USDC" ? 26 : 19;
      input.required = true;
      input.value = settingsValue(payload.fields[name], unit);
      label.append(title + " (" + unit + ")", input);
      items.append(label);
    }
    panel.append(items);
    container.append(panel);
  }
  settingsReady = true;
  settingsWritable = payload.writable;
  dirtySettings = false;
  settingsMessage(payload.writable ? (payload.saved ? "Loaded " + payload.filename + "." :
    "Using example values. Save to create " + payload.filename + ".") : "The example file is read-only.");
  renderControls();
}

async function loadSettings() {
  settingsMessage("Loading settings.");
  try {
    renderSettings(await api("/api/settings"));
  } catch (error) {
    settingsMessage(error.message);
  }
}

get("settings-form").addEventListener("input", () => {
  dirtySettings = true;
  settingsMessage("Unsaved settings.");
  renderControls();
});
get("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (get("save-settings").disabled) return;
  try {
    const values = Object.fromEntries([...event.currentTarget.querySelectorAll("input")]
      .map(input => [input.name, wireSetting(input)]));
    controlPending = true;
    renderControls();
    const saved = await api("/api/settings", values);
    renderSettings(saved);
    settingsMessage("Saved to " + saved.filename + ".");
  } catch (error) {
    settingsMessage(error.message);
  } finally {
    controlPending = false;
    renderControls();
  }
});

let trainingPending = false;
let trainingPoll;

function renderTraining(result) {
  const busy = trainingPending || result.state === "running";
  get("train-model").disabled = busy;
  get("train-demo").disabled = busy;
  get("training-file").disabled = busy;
  put("training-status", ({
    idle: "Choose an approved export or try the synthetic demo.",
    running: "Training on this PC…",
    error: result.error,
    complete: result.artifact ? "Candidate saved locally for review." : "Synthetic demo complete.",
  })[result.state]);

  const complete = result.state === "complete";
  get("training-result").hidden = !complete;
  if (!complete) return;
  const source = result.report.datasetSource === "binance-spot-research"
    ? "Binance Vision spot data. Non-commercial offline research only. " : "";
  put("training-output", result.artifact ? source + "Saved to models/" + result.artifact :
    "Synthetic hourly data. No model file was saved.");
  const folds = result.report.folds.map(fold => {
    const row = document.createElement("div");
    const dates = document.createElement("dt");
    const metrics = document.createElement("dd");
    dates.textContent = fold.startUtc.slice(0, 10) + " to " + fold.endUtc.slice(0, 10) +
      " UTC · " + fold.testRows + " labels";
    metrics.textContent = (100 * fold.accuracy).toFixed(1) + "% accuracy · " +
      (100 * fold.majorityAccuracy).toFixed(1) + "% majority baseline";
    row.append(dates, metrics);
    return row;
  });
  get("training-folds").replaceChildren(...folds);
}

async function loadTraining() {
  clearTimeout(trainingPoll);
  if (trainingPending || get("training").hidden) return;
  try {
    const result = await api("/api/training");
    if (trainingPending) return;
    renderTraining(result);
    if (result.state === "running") trainingPoll = setTimeout(loadTraining, 1000);
  } catch (error) {
    put("training-status", error.message);
  }
}

async function runTraining(data) {
  if (trainingPending) return;
  trainingPending = true;
  renderTraining({ state: "running" });
  let result;
  try {
    result = await api("/api/training", data);
  } catch (error) {
    result = { state: "error", error: error.message };
  } finally {
    trainingPending = false;
    renderTraining(result);
  }
}

get("training-form").addEventListener("submit", event => {
  event.preventDefault();
  const file = get("training-file").files[0];
  if (file && (file.size === 0 || file.size > 2 * 1024 * 1024)) {
    put("training-status", "Choose a nonempty CSV no larger than 2 MiB.");
    return;
  }
  if (file) runTraining(file);
});
get("train-demo").addEventListener("click", () => runTraining({ demo: true }));

const pageTitles = { overview: "Paper dashboard", settings: "Paper settings", training: "Training" };
for (const button of document.querySelectorAll("[data-screen]")) {
  button.addEventListener("click", () => {
    const screen = button.dataset.screen;
    for (const peer of button.parentElement.querySelectorAll("button")) {
      peer.setAttribute("aria-pressed", String(peer === button));
      get(peer.dataset.screen).hidden = peer !== button;
    }
    put("page-title", pageTitles[screen]);
    for (const id of ["paper-controls", "dashboard-session", "dashboard-refresh"]) {
      get(id).hidden = screen === "training";
    }
    if (screen === "settings" && !settingsReady) loadSettings();
    if (screen === "training") loadTraining();
  });
}
get("start-paper").addEventListener("click", () => act("start"));
get("pause-paper").addEventListener("click", () => act(snapshot.control?.pausedInPanel ? "resume" : "pause"));
get("stop-paper").addEventListener("click", () => act("stop"));

for (const button of document.querySelectorAll("[data-metric], [data-filter]")) {
  button.addEventListener("click", () => {
    for (const peer of button.parentElement.querySelectorAll("button")) {
      peer.setAttribute("aria-pressed", String(peer === button));
    }
    if (button.dataset.metric) {
      metric = button.dataset.metric;
      renderChart();
    } else {
      filter = button.dataset.filter;
      rowLimit = 8;
      renderDecisions();
    }
  });
}
get("more").addEventListener("click", () => { rowLimit += 8; renderDecisions(); });
get("refresh").addEventListener("click", refresh);
new ResizeObserver(() => renderChart()).observe(get("history"));
render();
refresh();
if (location.hash === "#training") document.querySelector('[data-screen="training"]').click();
setInterval(() => { if (!document.hidden) refresh(); }, 5000);
