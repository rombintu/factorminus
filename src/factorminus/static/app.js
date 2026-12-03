// Страница показа: портфель, покупка, плашка. Тексты плашки — только из ответа API.
const $ = (sel) => document.querySelector(sel);
const COLORS = ["#1f4fa3", "#b35c00", "#1b7a1b", "#8a1c7c", "#b00020", "#00707a",
  "#5c4a00", "#3d3d99", "#6b6b6b", "#7a3b00", "#2f5d2f", "#9c2f5c", "#004c66", "#555", "#0a8a6a"];
// Кто решил: laya решает, код проверяет её ответ по фактам.
const WHO = {
  laya: "решила laya",
  laya_review: "laya не уверена — решили правила",
  laya_unsupported: "ответ laya не подтвердился фактами — решили правила",
};
let factors = {};
let demo = null;
let step = 0;

function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

const pct = (x) => String(x).replace(".", ",") + "%";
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

function showPlaque(v) {
  $("#plaque").hidden = false;
  $("#plaque").className = "plaque " + v.severity;
  $("#headline").textContent = v.headline;
  $("#facts").replaceChildren(...v.facts.slice(0, 3).map((text) => el("li", text)));
  const who = WHO[v.trace.echelon] || "решили правила";
  $("#who").textContent = `${who} · ${Math.round(v.trace.latency_ms)} мс`;
  const hasShares = Object.keys(v.factors_after).length > 0;
  $("#shares").hidden = !hasShares;
  if (!hasShares) return;
  bar("#before", v.factors_before);
  bar("#after", v.factors_after);
  legend([...new Set([...Object.keys(v.factors_before), ...Object.keys(v.factors_after)])]);
}

function showError(text) {
  $("#plaque").hidden = false;
  $("#plaque").className = "plaque error";
  $("#headline").textContent = text;
  $("#facts").replaceChildren();
  $("#who").textContent = "";
  $("#shares").hidden = true;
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
  const resp = await fetch("/v1/verdict", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await resp.json();
  if (resp.ok) showPlaque(data);
  else if (data.error) showError(data.error);
  else showError("Запрос не принят: проверьте бумаги и суммы");
  return resp.ok;
}

function prefillStep() {
  const done = step >= demo.steps.length;
  $("#next").disabled = done;
  $("#next").textContent = done ? "Шаги закончились" : `Следующий шаг (${step + 1} из ${demo.steps.length})`;
  if (!done) [$("#buy-id").value, $("#buy-sum").value] = demo.steps[step];
}

function startDemo(d, button) {
  for (const b of document.querySelectorAll("#demos button")) b.classList.remove("active");
  button.classList.add("active");
  demo = d;
  step = 0;
  setPortfolio(d.portfolio, d.cash);
  $("#plaque").hidden = true;
  prefillStep();
}

async function nextStep() {
  const [buy, amount] = demo.steps[step];
  $("#next").disabled = true; // второй щелчок не отправит тот же шаг дважды
  if (!(await verdict(buy, amount))) {
    $("#next").disabled = false;
    return;
  }
  const { positions, cash } = readPortfolio();
  positions[buy] = (positions[buy] || 0) + amount;
  setPortfolio(positions, Math.max(0, cash - amount));
  step += 1;
  prefillStep();
}

async function init() {
  const health = await (await fetch("/health")).json();
  const judge = health.judge === "laya" ? "laya" : "правила";
  $("#status").textContent = `судья: ${judge} · данные: ${health.worlds.join(", ")} · свечи на ${health.candles}`;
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
$("#buy").onsubmit = (event) => {
  event.preventDefault();
  verdict($("#buy-id").value, $("#buy-sum").value);
};
init();
