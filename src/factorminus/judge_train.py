"""Обучение и оценка ИИ-судьи (fm judge train / fm judge eval).

Метки обучения — вердикты правил движка на случайных портфелях реальной и синтетической базы.
Контроль в обучении не участвует: 400 реальных и 400 синтетических портфелей, эталонные кейсы
(tests/cases.toml) и шаги демо (demo.toml). Порог «не уверена» ставится на калибровочной части.
"""

import json
import random
import time
import tomllib
from collections import Counter
from pathlib import Path

from . import db, judge, synth
from .contract import VerdictRequest
from .engine import Engine, expected

MERGE = {"reduces_skew": "positive", "adds_factor": "positive"}
CAP_REAL = {"duplicate": 400, "increases_concentration": 450, "increases_skew": 450, "positive": 450, "neutral": 450}  # fmt: skip
CAP_SYNTH = {k: 300 for k in CAP_REAL}  # 2200 реальных + 1500 синтетических, как в эксперименте 7
BANDS = (0.95, 0.90)
POOLS = {
    "real": 15000,
    "synth": 10000,
    "test": 400,
}  # пулы обучения (с запасом на редкие классы) и контроля
ROOT = Path(__file__).parent


def cls(verdict) -> str:
    return MERGE.get(str(verdict), str(verdict))


def request(pos: dict, cash: float, buy: str, amount: float) -> VerdictRequest:
    positions = [{"instrument_id": i, "value_rub": v} for i, v in pos.items()]
    return VerdictRequest(portfolio={"positions": positions, "cash_rub": cash},
                          operation="buy", instrument_id=buy, amount_rub=amount)  # fmt: skip


def labelled(engine: Engine, row: dict) -> dict:
    """Текст графа и вердикт правил: судья-«самописец» не решает (route=review)."""
    engine.judge = rec = judge.FakeJudge("neutral", "review")
    verdict = engine.verdict(request(row["pos"], row["cash"], row["buy"], row["amount"])).verdict
    return {**row, "text": rec.texts[-1], "cls": cls(verdict)}


def pool(engine: Engine, synth_flag: bool, n: int, seed: int, forbid=frozenset()) -> list[dict]:
    """Случайные портфели с упором на редкие случаи (дубли фондов, перекос), как в эксперименте 6."""
    rnd, w = random.Random(seed), engine.worlds[synth_flag]
    ids = [i for i in w.u.info if i in w.m.col]
    eq_funds = [i for i in ids if w.u.info[i]["role"] in ("index_fund", "active_fund")]
    by_factor = {}
    for i in ids:
        by_factor.setdefault(judge.main_factor(w.u, i), []).append(i)
    out, seen = [], set()
    while len(out) < n:
        k, mode = rnd.randint(3, 10), rnd.random()
        if mode < 0.2:  # фонд акций в портфеле и покупка фонда акций: дубли и близкие фонды
            held = [rnd.choice(eq_funds)] + rnd.sample(ids, k - 1)
        elif mode < 0.55:  # перекошенный портфель
            f = rnd.choice([f for f, v in by_factor.items() if len(v) >= 3])
            held = rnd.sample(by_factor[f], min(len(by_factor[f]), k // 2 + 1)) + rnd.sample(
                ids, k - k // 2 - 1
            )
        else:
            held = rnd.sample(ids, k)
        pos = {i: round(rnd.lognormvariate(11.5, 0.7), -3) for i in dict.fromkeys(held)}
        total, r = sum(pos.values()), rnd.random()
        cash = round(total * rnd.uniform(0.05, 0.25), -3)
        if mode < 0.2:
            buy = rnd.choice(eq_funds)
        elif r < 0.25:
            buy = rnd.choice(list(pos))
        elif r < 0.5:
            buy = rnd.choice(by_factor[judge.main_factor(w.u, rnd.choice(list(pos)))])
        else:
            buy = rnd.choice(ids)
        key = (frozenset(pos), buy)
        if key in seen or frozenset(pos) in forbid:
            continue
        seen.add(key)
        row = {
            "pos": pos,
            "cash": cash,
            "buy": buy,
            "amount": round((total + cash) * rnd.uniform(0.03, 0.12), -3),
        }
        out.append(labelled(engine, row))
    return out


def hand_and_demo(engines: dict) -> tuple[list, list, set]:
    """Эталонные кейсы и шаги демо с ручной разметкой; наборы бумаг их портфелей (до и после)."""
    hand, demo, forbid = [], [], set()
    for c in tomllib.loads((ROOT.parents[1] / "tests/cases.toml").read_text())["case"]:
        forbid.add(frozenset(c["portfolio"]))
        want = c.get("verdict", "*")
        if want != "*":
            row = {"set": "hand", "id": c["id"], "pos": c["portfolio"], "cash": c["cash"], "buy": c["buy"],
                   "amount": c["amount"], "want": sorted({cls(v) for v in (want if isinstance(want, list) else [want])})}  # fmt: skip
            hand.append(labelled(engines["synth"], row))
    for d in tomllib.loads((ROOT / "demo.toml").read_text())["demo"]:
        pos, cash = dict(d["portfolio"]), d["cash"]
        forbid.add(frozenset(pos))
        for (buy, amount), want in zip(d["steps"], d["expect"]):
            want = expected(want, True)
            if d["set"] in engines and want != "*":
                row = {"set": "demo", "id": f"{d['name']}: {buy}", "src": d["set"], "pos": dict(pos), "cash": cash,
                       "buy": buy, "amount": amount, "want": sorted({cls(v) for v in (want if isinstance(want, list) else [want])})}  # fmt: skip
                demo.append(labelled(engines[d["set"]], row))
            pos[buy], cash = pos.get(buy, 0) + amount, max(0, cash - amount)
            forbid.add(frozenset(pos))
    return hand, demo, forbid


def balanced(rows: list, cap: dict) -> list:
    taken, out = Counter(), []
    for r in rows:
        if taken[r["cls"]] < cap[r["cls"]]:
            out.append(r)
            taken[r["cls"]] += 1
    return out


def engines(real_db: Path) -> dict:
    mem = db.connect(":memory:")
    from .cli import write_synth  # синтетика с её фейковой разметкой, как в fm demo

    write_synth(mem)
    out = {"synth": Engine(mem, mcp=synth.OfflineMcp())}
    if Path(real_db).exists():
        out["real"] = Engine(db.connect(real_db))
    return out


def split_calibration(rows: list) -> tuple[list, list]:
    """Каждая четвёртая строка каждого класса — калибровка (25%, поровну по вердиктам)."""
    seen, fit, cal = Counter(), [], []
    for r in rows:
        (cal if seen[r["cls"]] % 4 == 0 else fit).append(r)
        seen[r["cls"]] += 1
    return fit, cal


def train(real_db: Path, out: Path, log=print) -> dict:
    started, eng = time.time(), engines(real_db)
    if "real" not in eng:
        raise ValueError("нет реальной базы: fm ingest && fm weights")
    hand, demo, forbid = hand_and_demo(eng)
    # Контроль — свои seed; его наборы бумаг, как и кейсы с демо, в обучение не попадают.
    test = [{**r, "set": f"test_{name}", "want": [r["cls"]]} for name, flag, seed in (("real", False, 101), ("synth", True, 103))
            for r in pool(eng[name], flag, POOLS["test"], seed=seed, forbid=forbid)]  # fmt: skip
    forbid = forbid | {frozenset(r["pos"]) for r in test}
    real = pool(eng["real"], False, POOLS["real"], seed=21, forbid=forbid)
    syn = pool(eng["synth"], True, POOLS["synth"], seed=33, forbid=forbid)
    rows = balanced(real, CAP_REAL) + balanced(syn, CAP_SYNTH)
    random.Random(5).shuffle(rows)
    fit, cal = split_calibration(rows)
    log(f"обучение {len(rows)} ({len(fit)} головы + {len(cal)} калибровка): {dict(Counter(r['cls'] for r in rows))}\n"
        f"контроль: {dict(Counter(r['set'] for r in test + hand + demo))}; подготовка {time.time() - started:.0f} с")  # fmt: skip
    import laya

    agent = laya.Agent(vegaml="0.8b")
    gold = lambda part: [{"state": r["text"], "gold": {"verdict": r["cls"]}} for r in part]  # noqa: E731
    report = agent.fit(gold(fit), questions=judge.QUESTIONS, calibration_rows=gold(cal), target_precision=BANDS[0])  # fmt: skip
    out.mkdir(parents=True, exist_ok=True)
    agent.save_calibration(str(out))
    agent.calibrate(gold(cal), questions=judge.QUESTIONS, target_precision=BANDS[1])
    agent.save_calibration(str(out / "band090"))
    (out / "control.json").write_text(json.dumps(test + hand + demo, ensure_ascii=False))
    head = report.get("heads", {}).get("verdict", {})
    summary = {"rows": len(rows), "fit": len(fit), "calibration": len(cal), "minutes": round((time.time() - started) / 60, 1),
               **{k: head.get(k) for k in ("cv_accuracy", "cv", "engine_accuracy", "chance", "used_by_auto")}}  # fmt: skip
    (out / "train.json").write_text(json.dumps({"summary": summary, "report": report}, ensure_ascii=False, default=str))  # fmt: skip
    log(json.dumps(summary, ensure_ascii=False, default=str))
    return summary


class Spy:
    """Судья-обёртка: запоминает последний ответ laya, чтобы сравнить его с итогом системы."""

    def __init__(self, inner):
        self.inner, self.last = inner, None

    def judge(self, text: str) -> judge.Judgement:
        self.last = self.inner.judge(text)
        return self.last


def evaluate(real_db: Path, heads: Path, log=print) -> dict:
    if not (heads / "control.json").exists() or not judge.available(heads):
        raise ValueError(f"в {heads} нет обученных голов и контроля: fm judge train")
    rows, eng = json.loads((heads / "control.json").read_text()), engines(real_db)
    spy = Spy(judge.LayaJudge(heads))
    spy.judge(rows[0]["text"])  # загрузка модели — вне замера времени
    times = []
    for r in rows:
        e = eng["real" if r["set"] == "test_real" or r.get("src") == "real" else "synth"]
        e.judge = spy
        t = time.perf_counter()
        resp = e.verdict(request(r["pos"], r["cash"], r["buy"], r["amount"]))
        times.append((time.perf_counter() - t) * 1000)
        r.update(laya=spy.last.verdict, route=spy.last.route, system=cls(resp.verdict), echelon=resp.trace.echelon,
                 downgrade=spy.last.route == "auto" and spy.last.verdict not in judge.WARNINGS and r["cls"] in judge.WARNINGS)  # fmt: skip
    spy.inner.agent.load_calibration(
        str(heads / "band090")
    )  # порог 0,90: ответы те же, меняется route
    for r in rows:
        r["route090"] = spy.inner.judge(r["text"]).route
    (heads / "eval.json").write_text(json.dumps(rows, ensure_ascii=False))
    times.sort()
    out = {"p50": times[len(times) // 2], "p95": times[int(len(times) * 0.95)], "sets": {}}
    for s in ("test_real", "test_synth", "hand", "demo"):
        part = [r for r in rows if r["set"] == s]
        out["sets"][s] = metrics(part)
    report(out, [r for r in rows if r["set"] == "demo"], log)
    return out


def share(part: list, ok) -> float | None:
    return sum(map(ok, part)) / len(part) if part else None


def metrics(part: list) -> dict:
    m = {"n": len(part), "laya": share(part, lambda r: r["laya"] in r["want"]),
         "system": share(part, lambda r: r["system"] in r["want"]),
         "echelon_laya": share(part, lambda r: r["echelon"] == "laya")}  # fmt: skip
    for band, key in zip(BANDS, ("route", "route090")):
        auto = [r for r in part if r[key] == "auto"]
        m[band] = {"auto": len(auto) / len(part), "auto_ok": share(auto, lambda r: r["laya"] in r["want"])}  # fmt: skip
    m["downgrade"] = [
        f"{r['buy']}: правила {r['cls']}, laya {r['laya']}" for r in part if r["downgrade"]
    ]
    return m


def report(out: dict, demo: list, log) -> None:
    pct = lambda x: "—" if x is None else f"{100 * x:.0f}%"  # noqa: E731
    log("набор        n    laya   laya auto: доля / точность   система   решила laya")
    for s, m in out["sets"].items():
        a = m[BANDS[0]]
        log(f"{s:<11} {m['n']:>4}  {pct(m['laya']):>5}   {pct(a['auto']):>5} / {pct(a['auto_ok']):>5}"
            f"           {pct(m['system']):>5}     {pct(m['echelon_laya']):>5}")  # fmt: skip
    log("порог band: доля ответов laya (auto) и её точность в них")
    for s, m in out["sets"].items():
        log(
            f"  {s:<11} "
            + "   ".join(f"{b}: {pct(m[b]['auto'])} / {pct(m[b]['auto_ok'])}" for b in BANDS)
        )
    log("шаги демо:")
    for r in demo:
        log(f"  {'✓' if r['system'] in r['want'] else '✗'} {r['id']}: система {r['system']} ({r['echelon']}), "
            f"laya {r['laya']} ({r['route']}), ожидалось {'/'.join(r['want'])}")  # fmt: skip
    log("попытки laya уверенно понизить предупреждение (решили правила):")
    for s, m in out["sets"].items():
        log(
            f"  {s:<11} {len(m['downgrade'])} из {m['n']}"
            + "".join(f"\n      {x}" for x in m["downgrade"][:3])
        )
    log(f"время вердикта с laya: p50 {out['p50']:.0f} мс, p95 {out['p95']:.0f} мс")
