"""Обучение и оценка ИИ-судьи (fm judge train / eval / gray-sample).

Метки обучения — вердикты правил на случайных портфелях реальной и синтетической базы, плюс
метки человека в серой зоне (gray_cases.toml). Случаи серой зоны с меткой правил в обучение
не идут: правила там молчат, и метка противоречила бы человеку.
Контроль в обучении не участвует: 400 реальных и 400 синтетических портфелей (seed 201 и 203;
старый контроль 2.5 — control_v1.json, seed 101 и 103), эталон, демо и gray_holdout.
Калибровка порога «не уверена» — отдельные строки пулов с естественной долей классов.
"""

import itertools
import json
import random
import time
import tomllib
from collections import Counter
from pathlib import Path

from . import db, judge, profiles, synth
from .contract import VerdictRequest
from .engine import Engine, expected

MERGE = {"reduces_skew": "positive", "adds_factor": "positive"}
CLASSES = ("duplicate", "increases_concentration", "increases_skew", "positive", "neutral")
TOTAL = {"real": 2200, "synth": 1500}  # строк обучения, как в 2.5
CAL = {"real": 540, "synth": 360}  # калибровка ≈ 900 строк, доля классов как в пуле
BANDS = (0.95, 0.90)
POOLS = {"real": 15000, "synth": 10000, "test": 400}  # пулы обучения и контроля
SEEDS = {"real": 21, "synth": 33, "control": (201, 203), "gray": (301, 303), "split": 7}
GRAY = {"close_fund": "G1", "skew_gray": "G2"}
GRAY_PER = 40  # случаев на зону и базу: 80 G1 + 80 G2
GRAY_HOLDOUT = 40  # из размеченных: в отложенный контроль, остальные — в обучение
GRAY_REPEAT = 3  # решение до оценки: 120 строк человека среди 3700 иначе теряются
ROOT = Path(__file__).parent


def cls(verdict) -> str:
    return MERGE.get(str(verdict), str(verdict))


def request(pos: dict, cash: float, buy: str, amount: float) -> VerdictRequest:
    positions = [{"instrument_id": i, "value_rub": v} for i, v in pos.items()]
    return VerdictRequest(portfolio={"positions": positions, "cash_rub": cash},
                          operation="buy", instrument_id=buy, amount_rub=amount)  # fmt: skip


def labelled(engine: Engine, row: dict) -> dict:
    """Текст графа, вердикт правил и зона серой зоны. Самописец отвечает positive: по decide
    такой ответ при любых фактах даёт ровно вердикт правил."""
    engine.judge = rec = judge.FakeJudge("positive", "review")
    resp = engine.verdict(request(row["pos"], row["cash"], row["buy"], row["amount"]))
    zone = next((GRAY[x] for x in resp.trace.rules_fired if x in GRAY), None)
    return {**row, "text": rec.texts[-1], "cls": cls(resp.verdict), "zone": zone}


def pool(engine: Engine, synth_flag: bool, n: int, seed: int, forbid=frozenset()) -> list[dict]:
    return list(itertools.islice(portfolios(engine, synth_flag, seed, forbid), n))


def portfolios(engine: Engine, synth_flag: bool, seed: int, forbid=frozenset()):
    """Случайные портфели с упором на редкие случаи (дубли фондов, перекос), как в эксперименте 6."""
    rnd, w = random.Random(seed), engine.worlds[synth_flag]
    ids = [i for i in w.u.info if i in w.m.col]
    eq_funds = [i for i in ids if w.u.info[i]["role"] in ("index_fund", "active_fund")]
    by_factor = {}
    for i in ids:
        by_factor.setdefault(judge.main_factor(w.u, i), []).append(i)
    seen = set()
    while True:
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
        yield labelled(engine, row)


def hand_and_demo(engines: dict) -> tuple[list, list, set]:
    """Эталонные кейсы и шаги демо с ручной разметкой; наборы бумаг их портфелей (до и после).
    Шаги серой зоны без метки человека идут с want ["*"]: для разметки, не для оценки."""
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
        for (buy, amount), raw in zip(d["steps"], d["expect"]):
            want = expected(raw, True)
            if d["set"] in engines and (want != "*" or isinstance(raw, dict)):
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


def split_pool(rows: list, total: int, n_cal: int) -> tuple[list, list]:
    """Калибровка — первые строки пула как есть (естественная доля классов); обучение — из
    остальных: нейтральные по их доле в пуле, прочие классы поровну. Серая зона — вне обоих."""
    rows = [r for r in rows if not r["zone"]]
    cal, rest = rows[:n_cal], rows[n_cal:]
    share = Counter(r["cls"] for r in rest)["neutral"] / len(rest)
    neutral = round(total * share)
    cap = {k: neutral if k == "neutral" else (total - neutral) // 4 for k in CLASSES}
    return balanced(rest, cap), cal


def engines(real_db: Path) -> dict:
    mem = db.connect(":memory:")
    from .cli import write_synth  # синтетика с её фейковой разметкой, как в fm demo

    write_synth(mem)
    out = {"synth": Engine(mem, mcp=synth.OfflineMcp())}
    if Path(real_db).exists():
        out["real"] = Engine(db.connect(real_db))
    return out


def gray_cases(out: Path, eng: dict) -> tuple[list, list]:
    """Размеченные случаи серой зоны из выборки: (обучение, gray_holdout), деление по seed.
    Текст графа пересчитывается: в файле — текст на момент разметки."""
    path = out / "gray_cases.toml"
    cases = tomllib.loads(path.read_text())["case"] if path.exists() else []
    done = [c for c in cases if c["set"] == "sample" and c["verdict"]]
    random.Random(SEEDS["split"]).shuffle(done)
    rows = [{**labelled(eng[c["src"]], {"pos": c["portfolio"], "cash": c["cash"], "buy": c["buy"], "amount": c["amount"]}),
             "set": "gray_holdout", "id": c["id"], "src": c["src"], "cls": c["verdict"], "want": [c["verdict"]]}
            for c in done]  # fmt: skip
    return rows[GRAY_HOLDOUT:], rows[:GRAY_HOLDOUT]


def portfolios_of(out: Path, name: str) -> set:
    path = out / name
    return {frozenset(r["pos"]) for r in json.loads(path.read_text())} if path.exists() else set()


def train(real_db: Path, out: Path, log=print) -> dict:
    started, eng = time.time(), engines(real_db)
    if "real" not in eng:
        raise ValueError("нет реальной базы: fm ingest && fm weights")
    _, _, forbid = hand_and_demo(eng)
    gray_fit, holdout = gray_cases(out, eng)
    forbid |= portfolios_of(out, "control_v1.json") | {
        frozenset(r["pos"]) for r in gray_fit + holdout
    }
    # Контроль — свои seed; его наборы бумаг, как и кейсы с демо, в обучение не попадают.
    test = [{**r, "set": f"test_{name}", "want": [r["cls"]]} for name, flag, seed in (("real", False, SEEDS["control"][0]), ("synth", True, SEEDS["control"][1]))
            for r in pool(eng[name], flag, POOLS["test"], seed=seed, forbid=forbid)]  # fmt: skip
    forbid = forbid | {frozenset(r["pos"]) for r in test}
    fit, cal = [], []
    for name, flag in (("real", False), ("synth", True)):
        part = pool(eng[name], flag, POOLS[name], seed=SEEDS[name], forbid=forbid)
        f, c = split_pool(part, TOTAL[name], CAL[name])
        fit, cal = fit + f, cal + c
    fit += gray_fit * GRAY_REPEAT
    random.Random(5).shuffle(fit)
    log(f"обучение {len(fit)} (из них серая зона {len(gray_fit)} × {GRAY_REPEAT}): {dict(Counter(r['cls'] for r in fit))}\n"
        f"калибровка {len(cal)}: {dict(Counter(r['cls'] for r in cal))}\n"
        f"контроль: {dict(Counter(r['set'] for r in test + holdout))}; подготовка {time.time() - started:.0f} с")  # fmt: skip
    import laya

    agent = laya.Agent(vegaml="0.8b")
    gold = lambda part: [{"state": r["text"], "gold": {"verdict": r["cls"]}} for r in part]  # noqa: E731
    report = agent.fit(gold(fit), questions=judge.QUESTIONS, calibration_rows=gold(cal), target_precision=BANDS[0])  # fmt: skip
    out.mkdir(parents=True, exist_ok=True)
    agent.save_calibration(str(out))
    agent.calibrate(gold(cal), questions=judge.QUESTIONS, target_precision=BANDS[1])
    agent.save_calibration(str(out / "band090"))
    (out / "control.json").write_text(json.dumps(test + holdout, ensure_ascii=False))
    head = report.get("heads", {}).get("verdict", {})
    summary = {"rows": len(fit), "calibration": len(cal), "gray": len(gray_fit), "minutes": round((time.time() - started) / 60, 1),
               **{k: head.get(k) for k in ("cv_accuracy", "cv", "engine_accuracy", "chance", "used_by_auto")}}  # fmt: skip
    (out / "train.json").write_text(json.dumps({"summary": summary, "report": report}, ensure_ascii=False, default=str))  # fmt: skip
    log(json.dumps(summary, ensure_ascii=False, default=str))
    return summary


INSTRUCTION = """# Разметка серой зоны: правила здесь молчат (вердикт neutral), решает человек.
# Вопрос один: нужно ли предупредить инвестора? Впишите verdict у каждого случая.
#  G1, близкий фонд: "duplicate", если покупка по сути добавляет тот же риск (те же крупные бумаги,
#      похожие веса, движутся вместе); "neutral", если фонд заметно другой по составу или стратегии.
#  G2, докупка в перекос: "increases_skew", если доля фактора уже большая и покупка заметно
#      её наращивает; "neutral", если рост — шум.
# set = "sample" — выборка (120 в обучение, 40 в отложенный контроль gray_holdout, seed 7);
# set = "control" — эталон и демо: размечаются тем же проходом, в обучение не идут.
"""


def common_holdings(u, a: str, b: str) -> str:
    """Общие бумаги двух фондов по известным составам: сумма min(весов) и пять крупнейших."""
    if (sh := judge.shared(u, a, b)) is None:
        return "составы известны не у обоих фондов"
    wa, wb = (u.members[profiles.comp_key(u.info[x])][1] for x in (a, b))
    name = lambda k: (u.info.get(k) or {}).get("ticker") or k  # noqa: E731
    return f"пересечение составов {judge.p(100 * sh[0])}: " + ", ".join(
        f"{name(k)} {judge.p(100 * wa[k])}/{judge.p(100 * wb[k])}" for k in sh[1][:5]
    )


def gray_case(eng: dict, r: dict, set_: str, cid: str, verdict: str = "") -> str:
    e = eng[r["src"]]
    e.judge = None
    resp = e.verdict(request(r["pos"], r["cash"], r["buy"], r["amount"]))
    lines = [f'[[case]]\nid = "{cid}"\nset = "{set_}"\nzone = "{r["zone"]}"\nsrc = "{r["src"]}"',
             f'buy = "{r["buy"]}"\namount = {int(r["amount"])}\ncash = {int(r["cash"])}',
             "portfolio = { " + ", ".join(f"{k} = {int(v)}" for k, v in r["pos"].items()) + " }",
             f"fact = {json.dumps(resp.headline, ensure_ascii=False)}"]  # fmt: skip
    if r["zone"] == "G1":
        fund = next(o.instrument_id for o in resp.overlaps if o.kind == "close_fund")
        u = e.worlds[r["src"] == "synth"].u
        lines.append(
            f"common = {json.dumps(common_holdings(u, r['buy'], fund), ensure_ascii=False)}"
        )
    hint = "duplicate или neutral" if r["zone"] == "G1" else "increases_skew или neutral"
    lines += [f"graph = '''\n{r['text']}'''", f'verdict = "{verdict}"  # {hint}']
    return "\n".join(lines)


def gray_sample(real_db: Path, out: Path, log=print, limit=60000) -> Path:
    """Случаи серой зоны (правила молчат) из отдельных пулов и из эталона с демо — на разметку."""
    eng = engines(real_db)
    hand, demo, forbid = hand_and_demo(eng)
    forbid |= portfolios_of(out, "control_v1.json") | portfolios_of(out, "control.json")
    blocks = [INSTRUCTION]
    for name, flag, seed in (("real", False, SEEDS["gray"][0]), ("synth", True, SEEDS["gray"][1])):
        if name not in eng:
            continue
        got = {"G1": [], "G2": []}
        for r in itertools.islice(portfolios(eng[name], flag, seed, forbid), limit):
            if r["zone"] and r["cls"] == "neutral" and len(got[r["zone"]]) < GRAY_PER:
                got[r["zone"]].append({**r, "src": name})
            if all(len(v) == GRAY_PER for v in got.values()):
                break
        log(f"{name}: G1 {len(got['G1'])}, G2 {len(got['G2'])}")
        for zone, part in got.items():
            blocks += [
                gray_case(eng, r, "sample", f"{zone}-{name}-{k:02d}") for k, r in enumerate(part, 1)
            ]
    blocks.append("# ---------- контроль: эталон и демо, в обучение не идут ----------")
    for r in hand + demo:
        if r["zone"]:
            told = r["want"][0] if r["id"] in ("C03", "L03") else ""  # метки уже даны в ТЗ 2.6
            blocks.append(
                gray_case(eng, {**r, "src": r.get("src", "synth")}, "control", r["id"], told)
            )
    path = out / "gray_cases.toml"
    path.write_text("\n\n".join(blocks) + "\n")
    return path


class Spy:
    """Судья-обёртка: запоминает последний ответ laya, чтобы сравнить его с итогом системы."""

    def __init__(self, inner):
        self.inner, self.last = inner, None

    def judge(self, text: str) -> judge.Judgement:
        self.last = self.inner.judge(text)
        return self.last


CONTROLS = ("control_v1.json", "control.json")


def evaluate(real_db: Path, heads: Path, controls=CONTROLS, log=print) -> dict:
    """Контроль из файлов (v1 — с суффиксом _v1) плюс эталон и демо по нынешним меткам человека."""
    files = [heads / f for f in controls if (heads / f).exists()]
    if not files or not judge.available(heads):
        raise ValueError(f"в {heads} нет обученных голов и контроля: fm judge train")
    eng = engines(real_db)
    hand, demo, _ = hand_and_demo(eng)
    rows = [r for r in hand + demo if "*" not in r["want"]]
    for f in files:
        sfx = "_v1" if "v1" in f.name else ""
        rows += [{**r, "set": r["set"] + sfx} for r in json.loads(f.read_text()) if r["set"] not in ("hand", "demo")]  # fmt: skip
        # эталон и демо в старом файле — с прежними метками; берутся из нынешних toml выше
    spy = Spy(judge.LayaJudge(heads))
    spy.judge(rows[0]["text"])  # загрузка модели — вне замера времени
    times = []
    for r in rows:
        e = eng["real" if r["set"].startswith("test_real") or r.get("src") == "real" else "synth"]
        e.judge = spy
        t = time.perf_counter()
        resp = e.verdict(request(r["pos"], r["cash"], r["buy"], r["amount"]))
        times.append((time.perf_counter() - t) * 1000)
        zone = next((GRAY[x] for x in resp.trace.rules_fired if x in GRAY), None)
        r.update(laya=spy.last.verdict, route=spy.last.route, system=cls(resp.verdict), echelon=resp.trace.echelon, zone=zone)  # fmt: skip
    spy.inner.agent.load_calibration(
        str(heads / "band090")
    )  # порог 0,90: ответы те же, меняется route
    for r in rows:
        r["route090"] = spy.inner.judge(r["text"]).route
    (heads / "eval.json").write_text(json.dumps(rows, ensure_ascii=False))
    times.sort()
    out = {"p50": times[len(times) // 2], "p95": times[int(len(times) * 0.95)], "sets": {}}
    for s in dict.fromkeys(r["set"] for r in rows):
        out["sets"][s] = metrics([r for r in rows if r["set"] == s])
    held = [r for r in rows if r["set"] == "gray_holdout"]
    gray = {"gray_holdout": held, **{f"gray_holdout {z}": [r for r in held if r["zone"] == z] for z in ("G1", "G2")},
            "эталон и демо": [r for r in rows if r["set"] in ("hand", "demo") and r["zone"]]}  # fmt: skip
    out["gray"] = {k: gray_metrics(v) for k, v in gray.items() if v}
    report(out, [r for r in rows if r["set"] == "demo"], log)
    return out


def share(part: list, ok) -> float | None:
    return sum(map(ok, part)) / len(part) if part else None


def metrics(part: list) -> dict:
    ok = lambda r: r["system"] in r["want"]  # noqa: E731
    mine = [r for r in part if r["echelon"] == "laya"]
    diff = [r for r in part if r["system"] != r["cls"]]
    m = {"n": len(part), "laya": share(part, lambda r: r["laya"] in r["want"]), "system": share(part, ok),
         "echelon_laya": share(part, lambda r: r["echelon"] == "laya"),
         **{f"laya_{rt}": (share(part, lambda r: r["echelon"] == "laya" and r["route"] == rt),
                           share([r for r in mine if r["route"] == rt], ok)) for rt in ("auto", "review")},
         "unsupported": share(part, lambda r: r["echelon"] == "laya_unsupported"),
         "unsupported_examples": [f"{r['buy']}: правила {r['cls']}, laya {r['laya']} ({r['route']})"
                                  for r in part if r["echelon"] == "laya_unsupported"][:3],
         "diff": (len(diff), sum(1 for r in diff if r["zone"]))}  # fmt: skip
    for band, key in zip(BANDS, ("route", "route090")):
        auto = [r for r in part if r[key] == "auto"]
        m[band] = {"auto": len(auto) / len(part), "auto_ok": share(auto, lambda r: r["laya"] in r["want"])}  # fmt: skip
    return m


def gray_metrics(part: list) -> dict:
    auto = [r for r in part if r["route"] == "auto"]
    return {"n": len(part), "rules": share(part, lambda r: "neutral" in r["want"]),
            "laya": share(part, lambda r: r["laya"] in r["want"]), "system": share(part, lambda r: r["system"] in r["want"]),
            "auto": (len(auto) / len(part), share(auto, lambda r: r["laya"] in r["want"]))}  # fmt: skip


def report(out: dict, demo: list, log) -> None:
    pct = lambda x: "—" if x is None else f"{100 * x:.0f}%"  # noqa: E731
    log("набор            n   laya одна  система  решила laya: всего / auto (точн.) / review (точн.)  страховка  итог ≠ правил (серая зона)")  # fmt: skip
    for s, m in out["sets"].items():
        (a, ao), (v, vo), (d, dg) = m["laya_auto"], m["laya_review"], m["diff"]
        log(f"{s:<14} {m['n']:>4}   {pct(m['laya']):>5}    {pct(m['system']):>5}    {pct(m['echelon_laya']):>5} / {pct(a)} ({pct(ao)}) / "
            f"{pct(v)} ({pct(vo)})        {pct(m['unsupported']):>5}      {d} из {m['n']} ({dg})")  # fmt: skip
    log("страховка (laya_unsupported), примеры:")
    for s, m in out["sets"].items():
        log(f"  {s:<14} " + ("; ".join(m["unsupported_examples"]) or "—"))
    log("порог band: доля уверенных ответов laya и её точность в них")
    for s, m in out["sets"].items():
        log(f"  {s:<14} " + "   ".join(f"{b}: {pct(m[b]['auto'])} / {pct(m[b]['auto_ok'])}" for b in BANDS))  # fmt: skip
    for k, g in out.get("gray", {}).items():
        log(f"серая зона, {k} (n={g['n']}): правила (всегда neutral) {pct(g['rules'])}, laya одна {pct(g['laya'])}, "
            f"система {pct(g['system'])}, уверенных {pct(g['auto'][0])} с точностью {pct(g['auto'][1])}")  # fmt: skip
    log("шаги демо:")
    for r in demo:
        log(f"  {'✓' if r['system'] in r['want'] else '✗'} {r['id']}: система {r['system']} ({r['echelon']}), "
            f"laya {r['laya']} ({r['route']}), ожидалось {'/'.join(r['want'])}")  # fmt: skip
    log(f"время вердикта с laya: p50 {out['p50']:.0f} мс, p95 {out['p95']:.0f} мс")
