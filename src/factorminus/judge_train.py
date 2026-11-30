"""Обучение и оценка ИИ-судьи laya (fm judge train / eval).

Метки обучения — вердикты правил на случайных портфелях и метки человека в серой зоне G1.
"""

import itertools
import json
import random
import time
import tomllib
from collections import Counter
from pathlib import Path

from . import db, judge, labeler, synth
from .contract import buy_request
from .engine import Engine, expected

MERGE = {"reduces_skew": "positive", "adds_factor": "positive"}
CLASSES = ("duplicate", "increases_concentration", "increases_skew", "positive", "neutral")
TOTAL = {"real": 2200, "synth": 1500}  # строк обучения
CAL = {"real": 540, "synth": 360}  # калибровка ≈ 900 строк, доля классов как в пуле
BAND = 0.95  # точность, при которой laya отвечает «уверена» (route auto)
POOLS = {"real": 15000, "synth": 10000, "test": 400}  # пулы обучения и контроля
SEEDS = {"real": 21, "synth": 33, "test_real": 201, "test_synth": 203, "split": 7}
GRAY_HOLDOUT = 40  # размеченных случаев в отложенный контроль gray_holdout
GRAY_REPEAT = 3  # строки человека повторяются в обучении, иначе теряются среди 3700
ROOT = Path(__file__).parent


def cls(verdict) -> str:
    return MERGE.get(str(verdict), str(verdict))


def wanted(raw) -> list[str]:
    """Допустимые классы из метки: строки или списка."""
    values = raw if isinstance(raw, list) else [raw]
    return sorted({cls(v) for v in values})


def labelled(engine: Engine, row: dict) -> dict:
    """Текст графа, вердикт правил и зона серой зоны. Ответ судьи positive при любых фактах
    даёт ровно вердикт правил (decide)."""
    engine.judge = rec = judge.FakeJudge("positive", "review")
    resp = engine.verdict(buy_request(row["pos"], row["cash"], row["buy"], row["amount"]))
    zone = "G1" if "close_fund" in resp.trace.rules_fired else None  # серая зона: близкий фонд
    return {**row, "text": rec.texts[-1], "cls": cls(resp.verdict), "zone": zone}


def engines(real_db: Path) -> dict:
    """Синтетика в памяти (с её разметкой, как в fm demo) и реальная база, если есть."""
    mem = db.connect(":memory:")
    labeler.write_synth(mem)
    out = {"synth": Engine(mem, mcp=synth.OfflineMcp())}
    if Path(real_db).exists():
        out["real"] = Engine(db.connect(real_db))
    return out


def random_portfolio(rnd, u, ids: list, eq_funds: list, by_factor: dict) -> tuple:
    """(портфель, деньги, покупка) с упором на редкие случаи: дубли фондов и перекос."""
    k, mode = rnd.randint(3, 10), rnd.random()
    if mode < 0.2:  # фонд акций в портфеле и покупка фонда акций: дубли и близкие фонды
        held = [rnd.choice(eq_funds)] + rnd.sample(ids, k - 1)
    elif mode < 0.55:  # перекошенный портфель
        f = rnd.choice([f for f, v in by_factor.items() if len(v) >= 3])
        held = rnd.sample(by_factor[f], min(len(by_factor[f]), k // 2 + 1))
        held += rnd.sample(ids, k - k // 2 - 1)
    else:
        held = rnd.sample(ids, k)
    pos = {i: round(rnd.lognormvariate(11.5, 0.7), -3) for i in dict.fromkeys(held)}
    r = rnd.random()
    cash = round(sum(pos.values()) * rnd.uniform(0.05, 0.25), -3)
    if mode < 0.2:
        buy = rnd.choice(eq_funds)
    elif r < 0.25:
        buy = rnd.choice(list(pos))
    elif r < 0.5:
        buy = rnd.choice(by_factor[judge.main_factor(u, rnd.choice(list(pos)))])
    else:
        buy = rnd.choice(ids)
    return pos, cash, buy


def portfolios(engine: Engine, synth_flag: bool, seed: int, forbid=frozenset()):
    """Бесконечный поток размеченных случайных портфелей без повторов и без наборов из forbid."""
    rnd, w = random.Random(seed), engine.worlds[synth_flag]
    ids = [i for i in w.u.info if i in w.m.col]
    eq_funds = [i for i in ids if w.u.info[i]["role"] in ("index_fund", "active_fund")]
    by_factor = {}
    for i in ids:
        by_factor.setdefault(judge.main_factor(w.u, i), []).append(i)
    seen = set()
    while True:
        pos, cash, buy = random_portfolio(rnd, w.u, ids, eq_funds, by_factor)
        key = (frozenset(pos), buy)
        if key in seen or key[0] in forbid:
            continue
        seen.add(key)
        amount = round((sum(pos.values()) + cash) * rnd.uniform(0.03, 0.12), -3)
        yield labelled(engine, {"pos": pos, "cash": cash, "buy": buy, "amount": amount})


def pool(engines_: dict, name: str, n: int, seed: int, forbid=frozenset()) -> list[dict]:
    rows = portfolios(engines_[name], name == "synth", seed, forbid)
    return list(itertools.islice(rows, n))


def hand_rows(engines_: dict) -> tuple[list, set]:
    """Эталонные кейсы с меткой человека и наборы бумаг всех кейсов."""
    rows, forbid = [], set()
    for c in tomllib.loads((ROOT.parents[1] / "tests/cases.toml").read_text())["case"]:
        forbid.add(frozenset(c["portfolio"]))
        if c.get("verdict", "*") == "*":
            continue
        row = {"set": "hand", "id": c["id"], "src": "synth", "pos": c["portfolio"]}
        row |= {"cash": c["cash"], "buy": c["buy"], "amount": c["amount"]}
        row["want"] = wanted(c["verdict"])
        rows.append(labelled(engines_["synth"], row))
    return rows, forbid


def demo_rows(engines_: dict) -> tuple[list, set]:
    """Шаги демо с ожиданием для судьи и наборы бумаг портфелей до и после каждого шага."""
    rows, forbid = [], set()
    for d in tomllib.loads((ROOT / "demo.toml").read_text())["demo"]:
        pos, cash = dict(d["portfolio"]), d["cash"]
        forbid.add(frozenset(pos))
        for (buy, amount), raw in zip(d["steps"], d["expect"]):
            want = expected(raw, True)
            if d["set"] in engines_ and want != "*":
                row = {"set": "demo", "id": f"{d['name']}: {buy}", "src": d["set"]}
                row |= {"pos": dict(pos), "cash": cash, "buy": buy, "amount": amount}
                row["want"] = wanted(want)
                rows.append(labelled(engines_[d["set"]], row))
            pos[buy] = pos.get(buy, 0) + amount
            cash = max(0, cash - amount)
            forbid.add(frozenset(pos))
    return rows, forbid


def split_pool(rows: list, total: int, n_cal: int) -> tuple[list, list]:
    """Калибровка — первые строки пула как есть (естественная доля классов); обучение — из
    остальных: нейтральные по их доле в пуле, прочие классы поровну. Серая зона — вне обоих."""
    rows = [r for r in rows if not r["zone"]]
    cal, rest = rows[:n_cal], rows[n_cal:]
    neutral = round(total * Counter(r["cls"] for r in rest)["neutral"] / len(rest))
    cap = {k: neutral if k == "neutral" else (total - neutral) // 4 for k in CLASSES}
    taken, fit = Counter(), []
    for r in rest:
        if taken[r["cls"]] < cap[r["cls"]]:
            fit.append(r)
            taken[r["cls"]] += 1
    return fit, cal


def gray_cases(out: Path, engines_: dict) -> tuple[list, list]:
    """Размеченные случаи серой зоны: (обучение, gray_holdout), деление по seed до обучения.
    Текст графа пересчитывается: в файле — текст на момент разметки."""
    path = out / "gray_cases.toml"
    cases = tomllib.loads(path.read_text())["case"] if path.exists() else []
    done = [c for c in cases if c["set"] == "sample" and c["verdict"]]
    random.Random(SEEDS["split"]).shuffle(done)
    rows = []
    for c in done:
        row = {"pos": c["portfolio"], "cash": c["cash"], "buy": c["buy"], "amount": c["amount"]}
        row = labelled(engines_[c["src"]], row)
        row |= {"set": "gray_holdout", "id": c["id"], "src": c["src"], "cls": c["verdict"]}
        rows.append(row | {"want": [c["verdict"]]})
    return rows[GRAY_HOLDOUT:], rows[:GRAY_HOLDOUT]


def training_rows(eng: dict, out: Path, log) -> tuple[list, list, list]:
    """(обучение, калибровка, контроль). Наборы бумаг контроля, эталона и демо в обучение
    не попадают."""
    forbid = hand_rows(eng)[1] | demo_rows(eng)[1]
    gray_fit, holdout = gray_cases(out, eng)
    forbid |= {frozenset(r["pos"]) for r in gray_fit + holdout}
    test = []
    for name in ("real", "synth"):
        part = pool(eng, name, POOLS["test"], SEEDS[f"test_{name}"], forbid)
        test += [{**r, "set": f"test_{name}", "src": name, "want": [r["cls"]]} for r in part]
    forbid |= {frozenset(r["pos"]) for r in test}
    fit, cal = [], []
    for name in ("real", "synth"):
        part = pool(eng, name, POOLS[name], SEEDS[name], forbid)
        f, c = split_pool(part, TOTAL[name], CAL[name])
        fit, cal = fit + f, cal + c
    fit += gray_fit * GRAY_REPEAT
    random.Random(5).shuffle(fit)
    log(f"обучение {len(fit)} (серая зона {len(gray_fit)} × {GRAY_REPEAT}): {classes(fit)}")
    log(f"калибровка {len(cal)}: {classes(cal)}; контроль {len(test) + len(holdout)}")
    return fit, cal, test + holdout


def classes(rows: list) -> dict:
    return dict(Counter(r["cls"] for r in rows))


def gold(rows: list) -> list[dict]:
    return [{"state": r["text"], "gold": {"verdict": r["cls"]}} for r in rows]


def train(real_db: Path, out: Path, log=print) -> dict:
    """Обучить головы laya, сохранить калибровку и контроль в out."""
    started, eng = time.time(), engines(real_db)
    if "real" not in eng:
        raise ValueError("нет реальной базы: fm ingest && fm weights")
    fit, cal, control = training_rows(eng, out, log)
    import laya

    agent = laya.Agent(vegaml="0.8b")
    report = agent.fit(
        gold(fit), questions=judge.QUESTIONS, calibration_rows=gold(cal), target_precision=BAND
    )
    out.mkdir(parents=True, exist_ok=True)
    agent.save_calibration(str(out))
    (out / "control.json").write_text(json.dumps(control, ensure_ascii=False))
    (out / "train.json").write_text(json.dumps(report, ensure_ascii=False, default=str))
    head = report.get("heads", {}).get("verdict", {})
    summary = {k: head.get(k) for k in ("cv_accuracy", "engine_accuracy", "used_by_auto")}
    summary["minutes"] = round((time.time() - started) / 60, 1)
    log(json.dumps(summary, ensure_ascii=False, default=str))
    return summary


def judged(eng: dict, laya_judge, row: dict) -> dict:
    """Вердикт системы с laya: ответ laya, его route, итог, echelon и время."""
    e = eng[row["src"]]
    e.judge = laya_judge
    started = time.perf_counter()
    resp = e.verdict(buy_request(row["pos"], row["cash"], row["buy"], row["amount"]))
    ms = (time.perf_counter() - started) * 1000
    answer = {"laya": laya_judge.last.verdict, "route": laya_judge.last.route, "ms": ms}
    return row | answer | {"system": cls(resp.verdict), "echelon": resp.trace.echelon}


def control_rows(eng: dict, heads: Path) -> list[dict]:
    """Контроль из обучения с пересчитанными текстом и вердиктом правил. Метка контроля —
    вердикт нынешних правил, у gray_holdout — метка человека."""
    rows = []
    for r in json.loads((heads / "control.json").read_text()):
        if r["set"] in ("hand", "demo"):
            continue  # эталон и демо — из нынешних toml
        src = r.get("src") or ("real" if r["set"] == "test_real" else "synth")
        row = labelled(eng[src], {**r, "src": src})
        if row["set"] != "gray_holdout":
            row["want"] = [row["cls"]]
        rows.append(row)
    return rows


def evaluate(real_db: Path, heads: Path, log=print) -> dict:
    """Таблица по наборам (контроль, gray_holdout, эталон, демо) и p95 вердикта с laya."""
    if not (heads / "control.json").exists() or not judge.available(heads):
        raise ValueError(f"в {heads} нет обученных голов и контроля: fm judge train")
    eng = engines(real_db)
    rows = hand_rows(eng)[0] + demo_rows(eng)[0] + control_rows(eng, heads)
    laya_judge = judge.LayaJudge(heads)
    laya_judge.judge(rows[0]["text"])  # загрузка модели — вне замера времени
    rows = [judged(eng, laya_judge, r) for r in rows]
    (heads / "eval.json").write_text(json.dumps(rows, ensure_ascii=False))
    sets = {}
    for r in rows:
        sets.setdefault(r["set"], []).append(r)
    times = sorted(r["ms"] for r in rows)
    out = {"sets": {s: metrics(part) for s, part in sets.items()}}
    out["p95"] = times[int(len(times) * 0.95)]
    report(out, log)
    return out


def share(rows: list, ok) -> float | None:
    return sum(map(ok, rows)) / len(rows) if rows else None


def metrics(rows: list) -> dict:
    sure = [r for r in rows if r["route"] == "auto"]
    return {
        "n": len(rows),
        "decided": share(rows, lambda r: r["echelon"] == "laya"),
        "sure_ok": share(sure, lambda r: r["laya"] in r["want"]),
        "laya": share(rows, lambda r: r["laya"] in r["want"]),
        "system": share(rows, lambda r: r["system"] in r["want"]),
        "rules": share(rows, lambda r: r["cls"] in r["want"]),
    }


def pct(x: float | None) -> str:
    return "—" if x is None else f"{100 * x:.0f}%"


def report(out: dict, log) -> None:
    log("набор              n  решила laya  уверенные: точность  laya одна  система  правила")
    for name, m in out["sets"].items():
        cells = [pct(m[k]) for k in ("decided", "sure_ok", "laya", "system", "rules")]
        widths = (11, 19, 9, 7, 7)
        row = "  ".join(f"{c:>{w}}" for c, w in zip(cells, widths))
        log(f"{name:<14} {m['n']:>6}  {row}")
    log(f"время вердикта с laya: p95 {out['p95']:.0f} мс")
