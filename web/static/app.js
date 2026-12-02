/* Quant Trader dashboard — frontend logic */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

// ── helpers ──────────────────────────────────────────────────────────────
function adminToken() {
  try { return localStorage.getItem("qt_admin_token") || ""; } catch { return ""; }
}

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json" };
  if (adminToken()) headers["X-Admin-Token"] = adminToken();
  const res = await fetch(path, { headers, ...opts });
  const data = await res.json().catch(() => ({}));
  if (res.status === 403 && path.startsWith("/api/agent")) {
    // Wrong or missing admin token: forget it and show the unlock box again.
    try { localStorage.removeItem("qt_admin_token"); } catch {}
    const lock = document.querySelector("#agent-lock");
    if (lock) lock.classList.remove("hidden");
  }
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

const fmtMoney = (n) =>
  "$" + Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtPct = (n) => `${n >= 0 ? "+" : ""}${Number(n).toFixed(2)}%`;
const signClass = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "zero");

let toastTimer;
function toast(msg, isErr = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "toast" + (isErr ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function busy(btn, on, label) {
  if (!btn) return;
  if (on) {
    btn.dataset.label = btn.textContent;
    btn.disabled = true;
    btn.innerHTML = `<span class="spinner"></span> ${label || "Working…"}`;
  } else {
    btn.disabled = false;
    btn.textContent = btn.dataset.label || btn.textContent;
  }
}

function sigCell(v) {
  const cls = v > 0 ? "p" : v < 0 ? "n" : "z";
  const txt = v > 0 ? "+1" : v < 0 ? "−1" : "0";
  return `<td class="num"><span class="sig ${cls}">${txt}</span></td>`;
}

// ── tab switching ──────────────────────────────────────────────────────────
$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".tab").forEach((t) => t.classList.remove("active"));
    $$(".panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    $("#" + tab.dataset.tab).classList.add("active");
  });
});

// ── Dashboard / portfolio ──────────────────────────────────────────────────
function renderPortfolio(p) {
  const flag = $("#price-flag");
  if (p.prices_live) {
    flag.classList.add("hidden");
  } else {
    flag.textContent = "⚠ prices offline — using entry prices";
    flag.classList.remove("hidden");
  }

  $("#portfolio-cards").innerHTML = `
    <div class="card"><div class="label">Total Value</div><div class="value">${fmtMoney(p.total_value)}</div></div>
    <div class="card"><div class="label">Cash</div><div class="value sm">${fmtMoney(p.cash)}</div></div>
    <div class="card"><div class="label">Holdings</div><div class="value sm">${fmtMoney(p.holdings_value)}</div></div>
    <div class="card"><div class="label">Total Return</div><div class="value ${signClass(p.return_pct)}">${fmtPct(p.return_pct)}</div></div>
    <div class="card"><div class="label">Drawdown</div><div class="value ${signClass(p.drawdown_pct)}">${fmtPct(p.drawdown_pct)}</div></div>
  `;

  const tbody = $("#positions-table tbody");
  if (!p.positions.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="6">No open positions.</td></tr>`;
    return;
  }
  tbody.innerHTML = p.positions
    .map(
      (pos) => `
    <tr>
      <td><strong>${pos.symbol}</strong></td>
      <td class="num">${pos.shares.toLocaleString()}</td>
      <td class="num">${fmtMoney(pos.entry_price)}</td>
      <td class="num">${fmtMoney(pos.price)}</td>
      <td class="num">${fmtMoney(pos.market_value)}</td>
      <td class="num ${signClass(pos.pnl_pct)}">${fmtPct(pos.pnl_pct)}</td>
    </tr>`
    )
    .join("");
}

async function loadPortfolio() {
  try {
    renderPortfolio(await api("/api/portfolio"));
  } catch (e) {
    toast(e.message, true);
  }
}

$("#refresh-portfolio").addEventListener("click", loadPortfolio);
$("#run-tick").addEventListener("click", async (e) => {
  busy(e.target, true, "Running…");
  try {
    renderPortfolio(await api("/api/paper/tick", { method: "POST" }));
    toast("Paper tick executed.");
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(e.target, false);
  }
});

// ── Signals ────────────────────────────────────────────────────────────────
async function loadSignals(e) {
  const btn = e?.target;
  busy(btn, true, "Loading…");
  try {
    const syms = $("#signal-symbols").value.trim();
    const q = syms ? "?symbols=" + encodeURIComponent(syms) : "";
    const data = await api("/api/signals" + q);
    $("#signals-asof").textContent = data.error
      ? data.error
      : `As of ${data.as_of} · score ≥ ${data.threshold} opens a long`;
    const tbody = $("#signals-table tbody");
    if (!data.signals.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="8">No signals available.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.signals
      .map((s) => {
        const pill = s.flag === "BUY"
          ? `<span class="pill buy">BUY</span>`
          : s.flag === "SELL"
          ? `<span class="pill sell">SELL</span>`
          : "";
        return `<tr>
          <td><strong>${s.symbol}</strong></td>
          <td class="num ${signClass(s.score)}"><strong>${s.score > 0 ? "+" : ""}${s.score}</strong></td>
          <td class="num">${fmtMoney(s.close)}</td>
          <td class="num">${s.rsi.toFixed(1)}</td>
          ${sigCell(s.rsi_sig)}${sigCell(s.bb_sig)}${sigCell(s.macd_sig)}
          <td>${pill}</td>
        </tr>`;
      })
      .join("");
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(btn, false);
  }
}
$("#load-signals").addEventListener("click", loadSignals);

// ── Backtest ───────────────────────────────────────────────────────────────
let equityChart, drawdownChart;

const CHART_DEFAULTS = {
  responsive: true,
  maintainAspectRatio: false,
  interaction: { mode: "index", intersect: false },
  plugins: { legend: { labels: { color: "#d7dce5", usePointStyle: true } } },
  scales: {
    x: { ticks: { color: "#8b93a7", maxTicksLimit: 10 }, grid: { color: "#1b2230" } },
    y: { ticks: { color: "#8b93a7" }, grid: { color: "#1b2230" } },
  },
};

function renderMetrics(metrics, target = "#metrics-cards") {
  const order = [
    "Total Return", "CAGR", "Sharpe Ratio", "Sortino Ratio",
    "Max Drawdown", "Calmar Ratio", "Buy & Hold Return", "Alpha (approx)",
    "Win Rate", "Total Trades", "Total PnL", "Stop Losses Hit",
  ];
  const keys = order.filter((k) => k in metrics).concat(
    Object.keys(metrics).filter((k) => !order.includes(k) && k !== "Period")
  );
  $(target).innerHTML = keys
    .map((k) => {
      const v = metrics[k];
      const cls = /^[+\-]/.test(String(v)) ? signClass(parseFloat(v)) : "";
      return `<div class="card"><div class="label">${k}</div><div class="value sm ${cls}">${v}</div></div>`;
    })
    .join("");
}

function renderEquityChart(eq) {
  const ctx = $("#equity-chart");
  equityChart?.destroy();
  equityChart = new Chart(ctx, {
    type: "line",
    data: {
      labels: eq.dates,
      datasets: [
        { label: "Strategy", data: eq.strategy, borderColor: "#4c8dff", backgroundColor: "rgba(76,141,255,0.08)", fill: true, pointRadius: 0, borderWidth: 1.8, tension: 0.05 },
        { label: "Buy & Hold", data: eq.buy_hold, borderColor: "#f5b942", borderDash: [5, 4], pointRadius: 0, borderWidth: 1.4, tension: 0.05 },
      ],
    },
    options: {
      ...CHART_DEFAULTS,
      scales: {
        ...CHART_DEFAULTS.scales,
        y: { ...CHART_DEFAULTS.scales.y, ticks: { ...CHART_DEFAULTS.scales.y.ticks, callback: (v) => "$" + (v / 1000).toFixed(0) + "k" } },
      },
    },
  });
}

function renderDrawdownChart(eq) {
  const ctx = $("#drawdown-chart");
  drawdownChart?.destroy();
  drawdownChart = new Chart(ctx, {
    type: "line",
    data: {
      labels: eq.dates,
      datasets: [
        { label: "Drawdown", data: eq.drawdown, borderColor: "#ff5d5d", backgroundColor: "rgba(255,93,93,0.18)", fill: true, pointRadius: 0, borderWidth: 1.2 },
      ],
    },
    options: {
      ...CHART_DEFAULTS,
      plugins: { legend: { display: false } },
      scales: {
        ...CHART_DEFAULTS.scales,
        y: { ...CHART_DEFAULTS.scales.y, ticks: { ...CHART_DEFAULTS.scales.y.ticks, callback: (v) => v.toFixed(0) + "%" } },
      },
    },
  });
}

function renderBtTrades(trades) {
  $("#bt-trade-count").textContent = trades.length ? `(${trades.length})` : "";
  const tbody = $("#bt-trades-table tbody");
  if (!trades.length) {
    tbody.innerHTML = `<tr class="empty-row"><td colspan="6">No trades.</td></tr>`;
    return;
  }
  tbody.innerHTML = trades
    .map((t) => `
      <tr>
        <td>${t.date}</td>
        <td><strong>${t.symbol}</strong></td>
        <td>${actionPill(t.action)}</td>
        <td class="num">${t.shares.toLocaleString()}</td>
        <td class="num">${fmtMoney(t.price)}</td>
        <td class="num ${signClass(t.pnl)}">${t.pnl ? fmtMoney(t.pnl) : "—"}</td>
      </tr>`)
    .join("");
}

function actionPill(a) {
  if (a === "BUY") return `<span class="pill buy">BUY</span>`;
  if (a === "SELL") return `<span class="pill sell">SELL</span>`;
  if (a === "STOP_LOSS") return `<span class="pill stop">STOP</span>`;
  return a;
}

$("#backtest-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#backtest-form button");
  busy(btn, true, "Running…");
  $("#bt-status").textContent = "Fetching data and running backtest…";
  try {
    const body = JSON.stringify({
      symbols: $("#bt-symbols").value.trim(),
      start: $("#bt-start").value,
      end: $("#bt-end").value,
    });
    const data = await api("/api/backtest", { method: "POST", body });
    lastBacktest = data;
    $("#bt-explanation").classList.add("hidden");
    $("#bt-status").textContent = `${data.symbols.length} symbols · ${data.start} → ${data.end}`;
    renderMetrics(data.metrics);
    renderEquityChart(data.equity);
    renderDrawdownChart(data.equity);
    renderBtTrades(data.trades);
    $("#bt-results").classList.remove("hidden");
  } catch (err) {
    $("#bt-status").textContent = "";
    toast(err.message, true);
  } finally {
    busy(btn, false);
  }
});

// ── Trades history ─────────────────────────────────────────────────────────
function renderTradeStats(s) {
  $("#trade-stats").innerHTML = `
    <div class="card"><div class="label">Closed Trades</div><div class="value sm">${s.closed_trades}</div></div>
    <div class="card"><div class="label">Win Rate</div><div class="value sm">${(s.win_rate * 100).toFixed(1)}%</div></div>
    <div class="card"><div class="label">Total P&amp;L</div><div class="value sm ${signClass(s.total_pnl)}">${fmtMoney(s.total_pnl)}</div></div>
    <div class="card"><div class="label">Avg P&amp;L</div><div class="value sm ${signClass(s.avg_pnl)}">${fmtMoney(s.avg_pnl)}</div></div>
  `;
}

async function loadTrades(e) {
  const btn = e?.target;
  busy(btn, true, "Loading…");
  try {
    const sym = $("#trade-symbol").value.trim();
    const q = sym ? "?symbol=" + encodeURIComponent(sym) : "";
    const data = await api("/api/trades" + q);
    renderTradeStats(data.stats);
    const tbody = $("#trades-table tbody");
    if (!data.trades.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="6">No trades recorded yet.</td></tr>`;
      return;
    }
    tbody.innerHTML = data.trades
      .map((t) => `
        <tr>
          <td>${t.time || ""}</td>
          <td><strong>${t.symbol || ""}</strong></td>
          <td>${actionPill(t.action || "")}</td>
          <td class="num">${(t.shares || 0).toLocaleString()}</td>
          <td class="num">${fmtMoney(t.price || 0)}</td>
          <td class="num ${signClass(t.pnl || 0)}">${t.pnl ? fmtMoney(t.pnl) : "—"}</td>
        </tr>`)
      .join("");
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(btn, false);
  }
}
$("#load-trades").addEventListener("click", loadTrades);

// ── init ───────────────────────────────────────────────────────────────────
async function init() {
  try {
    const cfg = await api("/api/config");
    $("#bt-start").value = cfg.default_start;
    $("#bt-end").value = cfg.default_end;
    $("#bt-symbols").placeholder = `blank = full universe (${cfg.universe.length})`;
  } catch (_) { /* non-fatal */ }
  loadPortfolio();
  loadTrades();
}
init();


// ── AI strategy ────────────────────────────────────────────────────────────
let lastBacktest = null;
let aiRunId = null;
let aiEquityChart;

const escapeHtml = (t) =>
  String(t).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function miniMarkdown(text) {
  return escapeHtml(text)
    .split(/\n{2,}/)
    .map((p) => `<p>${p.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/\n/g, "<br>")}</p>`)
    .join("");
}

const PARAM_LABELS = {
  rsi_oversold: (v) => `RSI buy < ${v}`,
  rsi_overbought: (v) => `RSI sell > ${v}`,
  rsi_period: (v) => `RSI period ${v}`,
  bb_period: (v) => `Bollinger ${v}d`,
  bb_std: (v) => `Bollinger ±${v}σ`,
  signal_threshold: (v) => `${v}+ signals to buy`,
  max_positions: (v) => `max ${v} positions`,
  position_size: (v) => `${(v * 100).toFixed(0)}% per position`,
  stop_loss_pct: (v) => `${(v * 100).toFixed(1)}% stop loss`,
};

function renderPlan(data) {
  const plan = data.plan;
  $("#ai-summary").textContent = plan.summary || "";
  const changed = { ...plan.strategy, ...plan.portfolio };
  const chips = [
    `<span class="chip on">${data.symbols.length} stocks: ${escapeHtml(data.symbols.join(", "))}</span>`,
    `<span class="chip on">${data.start} → ${data.end}</span>`,
    ...Object.entries(changed).map(([k, v]) =>
      `<span class="chip on">${escapeHtml(PARAM_LABELS[k] ? PARAM_LABELS[k](v) : `${k}=${v}`)}</span>`),
  ];
  if (!Object.keys(changed).length) chips.push(`<span class="chip">default settings</span>`);
  $("#ai-params").innerHTML = chips.join("");
  $("#ai-assumptions").innerHTML = (plan.assumptions || [])
    .map((a) => `<li>${escapeHtml(a)}</li>`).join("");
}

function renderAiEquity(eq) {
  aiEquityChart?.destroy();
  aiEquityChart = new Chart($("#ai-equity-chart"), {
    type: "line",
    data: {
      labels: eq.dates,
      datasets: [
        { label: "Your strategy", data: eq.strategy, borderColor: "#4c8dff", backgroundColor: "rgba(76,141,255,0.08)", fill: true, pointRadius: 0, borderWidth: 1.8, tension: 0.05 },
        { label: "Buy & Hold", data: eq.buy_hold, borderColor: "#f5b942", borderDash: [5, 4], pointRadius: 0, borderWidth: 1.4, tension: 0.05 },
      ],
    },
    options: {
      ...CHART_DEFAULTS,
      scales: {
        ...CHART_DEFAULTS.scales,
        y: { ...CHART_DEFAULTS.scales.y, ticks: { ...CHART_DEFAULTS.scales.y.ticks, callback: (v) => "$" + (v / 1000).toFixed(0) + "k" } },
      },
    },
  });
}

$$("#ai-examples .chip").forEach((chip) =>
  chip.addEventListener("click", () => { $("#ai-prompt").value = chip.textContent; $("#ai-prompt").focus(); }));

$("#ai-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const prompt = $("#ai-prompt").value.trim();
  if (!prompt) return toast("Describe a strategy first.", true);
  const btn = $("#ai-form button[type=submit]");
  busy(btn, true, "Thinking…");
  $("#ai-status").textContent = "Reading your idea, fetching prices, running the backtest…";
  try {
    const data = await api("/api/ai/strategy", { method: "POST", body: JSON.stringify({ prompt }) });
    aiRunId = data.run_id;
    $("#ai-status").textContent = "";
    renderPlan(data);
    $("#ai-explanation").innerHTML = miniMarkdown(data.explanation);
    renderMetrics(data.metrics, "#ai-metrics");
    renderAiEquity(data.equity);
    $$("#ai-feedback button").forEach((b) => (b.disabled = false));
    $("#ai-comment").value = "";
    $("#ai-results").classList.remove("hidden");
  } catch (err) {
    $("#ai-status").textContent = "";
    toast(err.message, true);
  } finally {
    busy(btn, false);
  }
});

async function sendFeedback(helpful, comment = "") {
  if (!aiRunId) return;
  await api("/api/ai/feedback", { method: "POST", body: JSON.stringify({ run_id: aiRunId, helpful, comment }) });
  toast("Thanks for the feedback!");
}

$$("#ai-feedback [data-helpful]").forEach((b) =>
  b.addEventListener("click", async () => {
    $$("#ai-feedback [data-helpful]").forEach((x) => (x.disabled = true));
    await sendFeedback(b.dataset.helpful === "1").catch((e) => toast(e.message, true));
  }));

$("#ai-comment-send").addEventListener("click", async () => {
  const c = $("#ai-comment").value.trim();
  if (!c) return;
  await sendFeedback(null, c).catch((e) => toast(e.message, true));
  $("#ai-comment").value = "";
});

$("#bt-explain").addEventListener("click", async () => {
  if (!lastBacktest) return;
  const btn = $("#bt-explain");
  busy(btn, true, "Explaining…");
  try {
    const data = await api("/api/ai/explain", {
      method: "POST",
      body: JSON.stringify({
        metrics: lastBacktest.metrics,
        trades: lastBacktest.trades,
        context: { symbols: lastBacktest.symbols, period: `${lastBacktest.start} to ${lastBacktest.end}`, settings: "default" },
      }),
    });
    $("#bt-explanation").innerHTML = miniMarkdown(data.explanation);
    $("#bt-explanation").classList.remove("hidden");
  } catch (err) {
    toast(err.message, true);
  } finally {
    busy(btn, false);
  }
});

api("/api/ai/status").then((s) => {
  const el = $("#ai-mode");
  el.textContent = s.ai_enabled ? "AI on" : "AI off · keyword mode";
  el.classList.remove("hidden");
}).catch(() => {});


// ── Strategy agent ─────────────────────────────────────────────────────────
const STATUS_LABELS = {
  pending: "Waiting for your approval", blocked: "Blocked by backtest check",
  applied_auto: "Applied automatically", approved: "Approved", rejected: "Rejected",
  no_change: "No change needed", superseded: "Replaced by a newer run",
};
const fmtParam = (k, v) => (PARAM_LABELS[k] ? PARAM_LABELS[k](v) : `${k}=${v}`);
const fmtWhen = (iso) => (iso ? new Date(iso).toLocaleString() : "—");

const SETTING_NAMES = {
  signal_threshold: "Signals needed to buy", max_positions: "Max positions", position_size: "Size per position",
  stop_loss_pct: "Stop loss", rsi_oversold: "RSI buy level", rsi_overbought: "RSI sell level",
  rsi_period: "RSI period (days)", bb_period: "Bollinger period (days)", bb_std: "Bollinger width (σ)",
};
const fmtSetting = (k, v) => (["position_size", "stop_loss_pct"].includes(k) ? `${(v * 100).toFixed(1)}%` : v);

function changeRows(p) {
  const rows = Object.entries(p.changes || {}).map(([k, c]) =>
    `<tr><td>${escapeHtml(SETTING_NAMES[k] || k)}</td><td class="num">${fmtSetting(k, c.from)}</td><td class="num">→ ${fmtSetting(k, c.to)}</td></tr>`);
  const ef = (p.excluded_from || []).join(", ") || "none", et = (p.excluded_to || []).join(", ") || "none";
  if (ef !== et) rows.push(`<tr><td>Stocks sitting out</td><td class="num">${escapeHtml(ef)}</td><td class="num">→ ${escapeHtml(et)}</td></tr>`);
  return rows.join("");
}

function metricCompare(v) {
  if (!v || !v.candidate) return "";
  const keys = [["total_return_pct", "Return %"], ["max_drawdown_pct", "Worst drop %"], ["sharpe", "Sharpe"], ["calmar", "Calmar"], ["closed_trades", "Trades"]];
  return `<table class="compact"><thead><tr><th>Backtest ${escapeHtml(v.window || "")}</th><th class="num">Current</th><th class="num">Proposed</th></tr></thead><tbody>
    ${keys.map(([k, l]) => `<tr><td>${l}</td><td class="num">${v.active[k]}</td><td class="num">${v.candidate[k]}</td></tr>`).join("")}
  </tbody></table>`;
}

function renderPending(state) {
  const p = state.pending, el = $("#agent-pending");
  if (!p) { el.classList.add("hidden"); return; }
  const v = { ...p.validation, window: `${p.window.start} → ${p.window.end}` };
  const notes = (p.symbol_notes || []).map((n) =>
    `<li><span class="sig ${n.sentiment > 0 ? "p" : n.sentiment < 0 ? "n" : "z"}">${n.sentiment > 0 ? "+" : ""}${n.sentiment}</span>
     <strong>${escapeHtml(n.symbol)}</strong> ${escapeHtml(n.note)}</li>`).join("");
  const news = (p.news_sample || []).slice(0, 10).map((n) =>
    `<li>[${escapeHtml(n.symbol)}] ${n.url ? `<a href="${escapeHtml(n.url)}" target="_blank" rel="noopener">${escapeHtml(n.title)}</a>` : escapeHtml(n.title)}
     <span class="muted">${escapeHtml(n.publisher || "")}</span></li>`).join("");
  const blocked = p.status === "blocked";
  el.innerHTML = `
    <div class="panel-head"><h3 class="section-title flush">Proposal · ${STATUS_LABELS[p.status] || p.status}</h3>
      <span class="muted">${fmtWhen(p.created_at)} · confidence ${escapeHtml(p.confidence)} · ${p.news_count} headlines</span></div>
    <p class="ai-summary">${escapeHtml(p.market_summary)}</p>
    <p>${escapeHtml(p.rationale)}</p>
    <div class="ai-grid">
      <div><table class="compact"><thead><tr><th>Setting</th><th class="num">Now</th><th class="num">Proposed</th></tr></thead>
        <tbody>${changeRows(p)}</tbody></table>
        ${(p.guardrail_notes || []).length ? `<ul class="ai-notes">${p.guardrail_notes.map((n) => `<li>${escapeHtml(n)}</li>`).join("")}</ul>` : ""}</div>
      <div>${metricCompare(v)}<ul class="ai-notes">${(p.validation.reasons || []).map((r) => `<li>${escapeHtml(r)}</li>`).join("")}</ul></div>
    </div>
    ${notes ? `<h3 class="section-title">News that mattered</h3><ul class="ai-notes plain">${notes}</ul>` : ""}
    ${news ? `<details><summary class="muted">Headlines read (${p.news_count})</summary><ul class="ai-notes">${news}</ul></details>` : ""}
    <div class="actions spaced">
      ${blocked ? `<span class="muted">This proposal failed the backtest check, so it can't be applied.</span>
                   <button class="btn ghost" data-decide="0">Dismiss</button>`
                : `<button class="btn primary" data-decide="1">Approve</button><button class="btn ghost" data-decide="0">Reject</button>`}
    </div>`;
  el.classList.remove("hidden");
  $$("[data-decide]", el).forEach((b) => b.addEventListener("click", async () => {
    busy(b, true, "Saving…");
    try {
      if (blocked) { renderAgent(await api("/api/agent")); return; }
      renderAgent(await api("/api/agent/decide", { method: "POST", body: JSON.stringify({ proposal_id: p.id, approve: b.dataset.decide === "1" }) }));
      toast(b.dataset.decide === "1" ? "Approved: new strategy version is active." : "Proposal rejected.");
    } catch (err) { toast(err.message, true); busy(b, false); }
  }));
}

function renderAgent(state) {
  const a = state.active;
  $("#agent-ai").textContent = state.ai_enabled ? `AI on · ${state.agent_model}` : "AI off · add an API key";
  $("#agent-ai").classList.remove("hidden");
  $("#agent-lock").classList.toggle("hidden", !(state.can_edit && !adminToken()) );
  if (state.goal) {
    $("#goal-text").value = state.goal.text;
    $("#goal-risk").value = state.goal.risk;
    $("#goal-dd").value = state.goal.max_drawdown_pct;
  }
  $$("input[name=agent-mode]").forEach((r) => (r.checked = r.value === state.mode));
  $("#agent-paused").checked = !!state.paused;
  const b = state.broker || { name: "internal" };
  $("#agent-broker").textContent = b.name === "internal"
    ? "Broker: simulation only (no external orders)."
    : `Broker: ${b.name} · ${b.live ? "LIVE — real money" : "paper account"}`;

  $("#agent-version").textContent = `v${a.version} · ${a.applied_by} · ${fmtWhen(a.applied_at)}`;
  const eff = { ...state.effective.strategy, ...state.effective.portfolio };
  const shown = ["signal_threshold", "max_positions", "position_size", "stop_loss_pct", "rsi_oversold", "rsi_overbought", "bb_std"];
  $("#agent-active").innerHTML = shown.map((k) =>
    `<span class="chip ${k in a.strategy || k in a.portfolio ? "on" : ""}">${escapeHtml(fmtParam(k, eff[k]))}</span>`).join("")
    + (a.excluded.length ? `<span class="chip on">sitting out: ${escapeHtml(a.excluded.join(", "))}</span>` : "");
  $("#agent-active-reason").textContent = a.reason || "";

  const hist = [a, ...(state.history || [])];
  $("#agent-history tbody").innerHTML = hist.map((h, i) => `
    <tr><td>v${h.version}${i === 0 ? ' <span class="pill buy">active</span>' : ""}</td><td>${fmtWhen(h.applied_at)}</td>
      <td>${escapeHtml(h.applied_by || "")}</td><td>${escapeHtml((h.reason || "").slice(0, 140))}</td>
      <td>${i === 0 ? "" : `<button class="btn ghost small" data-rollback="${h.version}">Restore</button>`}</td></tr>`).join("");
  $$("[data-rollback]").forEach((b) => b.addEventListener("click", async () => {
    try {
      renderAgent(await api("/api/agent/rollback", { method: "POST", body: JSON.stringify({ version: +b.dataset.rollback }) }));
      toast(`Restored v${b.dataset.rollback} as a new version.`);
    } catch (err) { toast(err.message, true); }
  }));

  $("#agent-runs tbody").innerHTML = (state.runs || []).map((r) => `
    <tr><td>${fmtWhen(r.created_at)}</td><td>${escapeHtml(r.trigger || "")}</td><td>${STATUS_LABELS[r.status] || r.status}</td>
      <td>${Object.keys(r.changes || {}).map(escapeHtml).join(", ") || "—"}</td><td>${escapeHtml(r.summary || "")}</td></tr>`).join("")
    || `<tr class="empty-row"><td colspan="5">No runs yet.</td></tr>`;
  renderPending(state);
}

async function loadAgent() {
  try { renderAgent(await api("/api/agent")); } catch (err) { toast(err.message, true); }
}

$("#agent-token-save").addEventListener("click", () => {
  try { localStorage.setItem("qt_admin_token", $("#agent-token").value.trim()); } catch {}
  loadAgent();
});

$("#agent-goal-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    renderAgent(await api("/api/agent/goal", { method: "POST", body: JSON.stringify({
      text: $("#goal-text").value, risk: $("#goal-risk").value, max_drawdown_pct: +$("#goal-dd").value }) }));
    toast("Goal saved.");
  } catch (err) { toast(err.message, true); }
});

$$("input[name=agent-mode]").forEach((r) => r.addEventListener("change", async () => {
  try {
    renderAgent(await api("/api/agent/settings", { method: "POST", body: JSON.stringify({ mode: r.value }) }));
    toast(r.value === "auto" ? "Changes that pass the check will apply automatically." : "Proposals will wait for your approval.");
  } catch (err) { toast(err.message, true); loadAgent(); }
}));

$("#agent-paused").addEventListener("change", async (e) => {
  try {
    renderAgent(await api("/api/agent/settings", { method: "POST", body: JSON.stringify({ paused: e.target.checked }) }));
    toast(e.target.checked ? "Trading paused." : "Trading resumed.");
  } catch (err) { toast(err.message, true); loadAgent(); }
});

$("#agent-run").addEventListener("click", async () => {
  const btn = $("#agent-run");
  busy(btn, true, "Reading news…");
  try {
    const data = await api("/api/agent/run", { method: "POST" });
    renderAgent(data.state);
    toast(STATUS_LABELS[data.proposal.status] || data.proposal.status);
  } catch (err) { toast(err.message, true); }
  finally { busy(btn, false); }
});

$$(".tab").forEach((t) => t.addEventListener("click", () => { if (t.dataset.tab === "agent") loadAgent(); }));
