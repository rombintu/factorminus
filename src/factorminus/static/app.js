// Страница показа: портфель, покупка, плашка и решение инвестора.
// Цифры и факты плашки — только из ответа API, страница их не пересчитывает.
const $ = (sel) => document.querySelector(sel);
const COLORS = ["#1f4fa3", "#b35c00", "#1b7a1b", "#8a1c7c", "#b00020", "#00707a",
  "#5c4a00", "#3d3d99", "#6b6b6b", "#7a3b00", "#2f5d2f", "#9c2f5c", "#004c66", "#555", "#0a8a6a"];
// Кто решил: laya решает, код проверяет её ответ по фактам.
const WHO = {
  laya: "решила laya",
  laya_review: "laya не уверена — решили правила",
  laya_unsupported: "ответ laya не подтвердился фактами — решили правила",
};
const KINDS = {
  same_index: "тот же индекс",
  hidden_duplicate: "скрытый дубль",
  close_fund: "близкий фонд",
  same_issuer: "тот же эмитент",
  shock_cofall: "падали вместе в худшие дни рынка",
};
// Пометки плашки по смыслу AI/SCENARIO.md.
const FLAGS = {
  preliminary: "предварительно, по свежим данным",
  description_based: "оценка по описанию",
  portfolio_not_considered: "ваш портфель не учтён",
  index_weights_stale: "веса индекса старше 60 дней",
  composition_unknown: "состав части фондов неизвестен",
  low_confidence: "низкая уверенность",
};
const PARTS = { factors: "факторы", issuers: "эмитенты", prices: "цены" };
const DATES = { candles: "свечи", index_weights: "веса индекса", fund_holdings: "составы фондов" };
const NO_VERDICT = ["unavailable", "no_data"];
let factors = {};
let demo = null;
let step = 0;
let pending = null; // покупка на плашке, ждёт решения: { buy, amount }

function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

const pct = (x) => String(x).replace(".", ",") + "%";
const num = (x, digits = 2) => x.toFixed(digits).replace(".", ",");
const day = (iso) => iso.split("-").reverse().join(".");
const factorName = (key) => factors[key] || key;
const color = (key) => COLORS[Math.max(0, Object.keys(factors).indexOf(key)) % COLORS.length];

function addRow(id = "", sum = "") {
  const tr = el("tr");
  const idInput = Object.assign(el("input"), { className: "id", value: id });
  idInput.setAttribute("list", "ids");
  const sumInput = Object.assign(el("input"), { className: "sum", type: "number", min: 0, step: "any", value: sum });
  const del = Object.assign(el("button", "✕"), { type: "button", title: "Удалить строку" });
  del.onclick = () => tr.remove();
  for (const node of [idInput, sumInput, del]) {
    const td = el("td");
    td.append(node);
    tr.append(td);
  }
  $("#rows").append(tr);
}

function setPortfolio(positions, cash) {
  $("#rows").replaceChildren();
  for (const [id, sum] of Object.entries(positions)) addRow(id, sum);
  $("#cash").value = cash;
}

function readPortfolio() {
  const positions = {};
  for (const tr of document.querySelectorAll("#rows tr")) {
    const id = tr.querySelector(".id").value.trim().toUpperCase();
    const sum = Number(tr.querySelector(".sum").value);
    if (id && sum > 0) positions[id] = (positions[id] || 0) + sum;
  }
  return { positions, cash: Number($("#cash").value) || 0 };
}

function bar(target, shares) {
  $(target).replaceChildren();
  for (const [key, share] of Object.entries(shares)) {
    const part = el("span", share >= 12 ? pct(share) : "");
    part.style.width = share + "%";
    part.style.background = color(key);
    part.title = `${factorName(key)} ${pct(share)}`;
    $(target).append(part);
  }
}

function legend(keys) {
  $("#legend").replaceChildren();
  for (const key of keys) {
    const item = el("span", factorName(key));
    const chip = el("i");
    chip.style.background = color(key);
    item.prepend(chip);
    $("#legend").append(item);
  }
}

function list(title, lines) {
  if (!lines.length) return;
  const ul = el("ul");
  ul.append(...lines.map((text) => el("li", text)));
  $("#details").append(el("h4", title), ul);
}

// «Подробнее»: поля ответа API как есть; пустые значения не показываются.
function details(v) {
  $("#details").replaceChildren();
  list("Связи с портфелем", v.overlaps.map((o) => {
    const parts = [KINDS[o.kind] || o.kind];
    if (o.correlation != null) parts.push(`корреляция ${num(o.correlation)}`);
    if (o.duplicate_score != null) parts.push(`сходство ${Math.round(o.duplicate_score * 100)}%`);
    return `${o.instrument_id}: ${parts.join(", ")}`;
  }));
  if (v.correlation_to_portfolio != null) list("Корреляция с портфелем", [num(v.correlation_to_portfolio)]);
  const issuers = Object.entries(v.issuers_after).sort((a, b) => b[1] - a[1]).slice(0, 5);
  list("Эмитенты с учётом фондов: до → после",
    issuers.map(([name, after]) => `${name}: ${pct(v.issuers_before[name] || 0)} → ${pct(after)}`));
  const d = v.diversification;
  const parts = Object.entries(PARTS).filter(([k]) => d && d.after[k] != null)
    .map(([k, name]) => `${name} ${d.before[k] == null ? "—" : num(d.before[k], 1)} → ${num(d.after[k], 1)}`);
  list("Диверсификация: сколько независимых бумаг заменяет портфель", parts.length ? [parts.join("; ")] : []);
  list("Пометки", v.flags.map((f) => FLAGS[f] || f));
  const dates = Object.entries(v.data_as_of).filter(([, iso]) => iso).map(([k, iso]) => `${DATES[k] || k} на ${day(iso)}`);
  if (dates.length) $("#details").append(Object.assign(el("p", "Данные: " + dates.join(" · ")), { className: "note" }));
  return $("#details").childElementCount > 0;
}

// Плашка: cls — цвет; v — вердикт API (нет при сбое и ошибке); canBuy — «Подтвердить покупку».
function show(cls, headline, v = null, canBuy = true) {
  $("#plaque").hidden = false;
  $("#plaque").className = "plaque " + cls;
  $("#headline").textContent = headline;
  $("#facts").replaceChildren(...(v ? v.facts.slice(0, 3) : []).map((text) => el("li", text)));
  $("#no-block").hidden = cls !== "off";
  $("#more").open = false;
  $("#more").hidden = !(v && details(v));
  $("#who").textContent = v ? `${WHO[v.trace.echelon] || "решили правила"} · ${Math.round(v.trace.latency_ms)} мс` : "";
  $("#confirm").hidden = !canBuy;
  const hasShares = v && Object.keys(v.factors_after).length > 0;
  $("#shares").hidden = !hasShares;
  if (!hasShares) return;
  $("#shares-title").textContent = "Доли факторов";
  bar("#before", v.factors_before);
  bar("#after", v.factors_after);
  legend([...new Set([...Object.keys(v.factors_before), ...Object.keys(v.factors_after)])]);
}

async function verdict(buy, amount) {
  const { positions, cash } = readPortfolio();
  const body = {
    portfolio: {
      positions: Object.entries(positions).map(([id, sum]) => ({ instrument_id: id, value_rub: sum })),
      cash_rub: cash,
    },
    operation: "buy",
    instrument_id: buy.trim().toUpperCase(),
    amount_rub: Number(amount),
  };
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 10000); // сервис молчит 10 с — проверки нет
  let resp = null;
  let data = {};
  try {
    resp = await fetch("/v1/verdict", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    data = await resp.json();
  } catch {
    resp = null; // сеть, таймаут или ответ 5xx не в JSON
  } finally {
    clearTimeout(timer);
  }
  pending = { buy: body.instrument_id, amount: body.amount_rub };
  if (!resp || resp.status >= 500) show("off", "Проверка сейчас недоступна");
  else if (!resp.ok) show("error", data.error || "Запрос не принят: проверьте бумаги и суммы", null, false);
  else if (NO_VERDICT.includes(data.verdict)) show("off", data.headline);
  else show(data.severity, data.headline, data);
}

// После подтверждения полосы долей остаются: это новая структура портфеля.
function closePlaque(bought = false) {
  $("#plaque").hidden = true;
  if (bought) $("#shares-title").textContent = `Новая структура: после покупки ${pending.buy}`;
  else $("#shares").hidden = true;
  pending = null;
}

function confirmBuy() {
  const { positions, cash } = readPortfolio();
  positions[pending.buy] = (positions[pending.buy] || 0) + pending.amount;
  setPortfolio(positions, Math.max(0, cash - pending.amount));
  closePlaque(true);
}

function fillStep() {
  [$("#buy-id").value, $("#buy-sum").value] = demo.steps[step];
}

function stepLabel() {
  const done = step >= demo.steps.length;
  $("#next").disabled = done;
  $("#next").textContent = done ? "Шаги закончились" : `Следующий шаг (${step + 1} из ${demo.steps.length})`;
}

function startDemo(d, button) {
  for (const b of document.querySelectorAll("#demos button")) b.classList.remove("active");
  button.classList.add("active");
  demo = d;
  step = 0;
  setPortfolio(d.portfolio, d.cash);
  $("#plaque").hidden = $("#shares").hidden = true;
  pending = null;
  fillStep();
  stepLabel();
}

// Шаг демо только запрашивает плашку; бумагу добавляет «Подтвердить покупку».
async function nextStep() {
  fillStep();
  $("#next").disabled = true; // второй щелчок не отправит тот же шаг дважды
  await verdict(...demo.steps[step]);
  step += 1;
  stepLabel();
}

async function init() {
  const health = await (await fetch("/health")).json();
  const judge = health.judge === "laya" ? "laya" : "правила";
  const hint = health.worlds.includes("real") ? "" : " · реальных бумаг нет: make data";
  $("#status").textContent = `судья: ${judge} · данные: ${health.worlds.join(", ")} · свечи на ${health.candles}${hint}`;
  const data = await (await fetch("/v1/demo")).json();
  factors = data.factors;
  const ids = new Set();
  for (const d of data.demos) {
    const button = el("button", d.name);
    button.type = "button";
    button.onclick = () => startDemo(d, button);
    $("#demos").append(button);
    for (const id of [...Object.keys(d.portfolio), ...d.steps.map((s) => s[0])]) ids.add(id);
  }
  $("#ids").replaceChildren(...[...ids].sort().map((id) => Object.assign(el("option"), { value: id })));
  addRow();
}

$("#add").onclick = () => addRow();
$("#next").onclick = nextStep;
$("#confirm").onclick = confirmBuy;
$("#refuse").onclick = () => closePlaque();
$("#change").onclick = () => {
  closePlaque();
  $("#buy-sum").focus();
};
$("#buy").onsubmit = (event) => {
  event.preventDefault();
  verdict($("#buy-id").value, $("#buy-sum").value);
};
init().catch(() => ($("#status").textContent = "сервис сейчас недоступен"));
