"""Правила R1–R10. Каждое — функция от контекста движка, возвращает факты или None."""

from typing import NamedTuple

from . import labeler, market, profiles, rules
from .texts import factor, num, pct, render

R = rules


class Fact(NamedTuple):
    rule: str
    verdict: str | None  # None — факт без вердикта (R9, R10, близкий фонд, кластер ставки)
    text: str
    overlap: dict | None = None
    flag: str | None = None
    gray: str | None = None  # пограничный факт: предупреждение, до которого laya может поднять


def tick(c, iid: str) -> str:
    return c["u"].info[iid]["ticker"] or iid


def issuer_of(row: dict) -> str | None:
    """Эмитент, по которому считается концентрация. У госдолга и фондов его нет."""
    return row["issuer"] if row["issuer"] and row["role"] != "ofz" else None


def same_issuer_as(c, iid: str, name: str | None) -> bool:
    """Бумага iid того же эмитента, что name (без учёта регистра); у госдолга эмитента нет."""
    return bool(name) and (issuer_of(c["u"].info[iid]) or "").casefold() == name.casefold()


def share_of(shares: dict, name: str) -> float:
    return sum(v for k, v in shares.items() if k.casefold() == name.casefold())


def overlap(c, iid: str, kind: str, correlation=None) -> dict:
    p = market.pair(c["m"], c["buy"], iid) if correlation is None else None
    corr = correlation if correlation is not None else (p or {}).get("corr")
    score = dup_score(c, iid)
    return {
        "instrument_id": iid,
        "kind": kind,
        "correlation": None if corr is None else round(corr, 2),
        "duplicate_score": None if score is None else round(score, 2),
    }


def dup_score(c, iid: str) -> float | None:
    key = "|".join(sorted((c["buy"], iid)))
    return (c["w"].labels.get(("duplicate", key)) or {}).get("score")


def funds(c, ids) -> list[str]:
    return [i for i in ids if i != c["buy"] and c["u"].info[i]["kind"] == "etf"]


def same_index(c):
    """R1: покупаемый индексный фонд повторяет индекс фонда из портфеля."""
    row = c["row"]
    if row["role"] != "index_fund" or not row["index_id"]:
        return None
    twins = [
        f
        for f in funds(c, c["before"])
        if c["u"].info[f]["role"] == "index_fund" and c["u"].info[f]["index_id"] == row["index_id"]
    ]
    if not twins:
        return None
    text = render("same_index", buy=tick(c, c["buy"]), fund=", ".join(tick(c, f) for f in twins))
    return [
        Fact("same_index", "duplicate", text if k == 0 else "", overlap(c, f, "same_index"))
        for k, f in enumerate(twins)
    ]


def hidden_duplicate(c):
    """R2: скрытый дубль по корреляции и ошибке слежения; описание решает серую зону."""
    if c["row"]["kind"] != "etf":
        return None
    out, index_id, seen = [], c["row"]["index_id"], set()
    for f in funds(c, c["before"]):
        if index_id and c["u"].info[f]["index_id"] == index_id:
            continue  # это R1
        twin, p = best_pair(c, f)
        if twin in seen:
            continue  # фонды на один индекс — один факт
        seen.add(twin)
        if p and p["corr"] is not None and p["corr"] >= R.DUP_CORR and p["te"] is not None:
            out.append(fund_fact(c, f, twin, p))
    return out


def fund_fact(c, f: str, twin: str, p: dict) -> Fact:
    """Дубль или близкий фонд: te ≤ DUP_TE, а до DUP_TE_MAX — если описания совпадают."""
    score, te = dup_score(c, twin), p["te"]  # описание и ряд — от одного и того же фонда
    unsure = labeler.unsure(score)
    blocked = unsure or (score is not None and score < R.UNSURE[0])
    by_text = te <= R.DUP_TE_MAX and score is not None and score >= R.DUP_SCORE
    dup = not blocked and (te <= R.DUP_TE or by_text)
    kind = "hidden_duplicate" if dup else "close_fund"
    gray = None if dup or not R.DUP_TE < te <= R.DUP_TE_MAX else "duplicate"  # серая зона G1
    mine = "ваш" if dup else "вашему"
    # Цифры — того фонда, что назван: чужой фонд на тот же индекс называется явно.
    held = f"{mine} {tick(c, f)}"
    if twin != f:
        held = f"{tick(c, twin)} (тот же индекс, что ваш {tick(c, f)})"
    values = {"buy": tick(c, c["buy"]), "fund": held, "corr": num(p["corr"])}
    text = render(kind, te=pct(100 * te, 0), **values)
    flag = "low_confidence" if unsure else None
    return Fact(kind, "duplicate" if dup else None, text, overlap(c, f, kind), flag, gray)


def best_pair(c, f: str) -> tuple[str, dict | None]:
    """Пара с фондом портфеля. Фонды на один индекс — одна связь: берётся лучший из них,
    иначе вердикт зависел бы от времени закрытия и истории конкретного фонда."""
    idx = c["u"].info[f]["index_id"] if c["u"].info[f]["role"] == "index_fund" else None
    twins = [
        g
        for g, r in c["u"].info.items()
        if idx and r["role"] == "index_fund" and r["index_id"] == idx
    ]
    pairs = [
        (g, p)
        for g in twins or [f]
        if (p := market.pair(c["m"], c["buy"], g)) and p["corr"] is not None
    ]
    return max(pairs, key=lambda gp: gp[1]["corr"], default=(f, None))


def same_instrument(c):
    """R3: бумага уже в портфеле, сквозная доля эмитента после ≥ 15%."""
    name = issuer_of(c["row"])
    if c["buy"] not in c["before"] or not name:
        return None
    after = share_of(c["ea"]["issuers"], name)
    if after < R.ISSUER_MAX:
        return None
    return Fact(
        "same_instrument",
        "increases_concentration",
        render("same_instrument", issuer=c["row"]["issuer"], after=pct(after)),
    )


def same_issuer(c):
    """R4: в портфеле другая бумага того же эмитента (кроме госдолга)."""
    name = issuer_of(c["row"])
    others = [i for i in c["before"] if i != c["buy"] and same_issuer_as(c, i, name)]
    if not others:
        return None
    return Fact(
        "same_issuer",
        "increases_concentration",
        render("same_issuer", other=tick(c, others[0])),
        overlap(c, others[0], "same_issuer"),
    )


def lookthrough(c):
    """R5: сквозная доля эмитента после ≥ 15%, из неё ≥ 2 п.п. через фонды."""
    name = issuer_of(c["row"])
    if not name:
        return None
    after, via = share_of(c["ea"]["issuers"], name), share_of(c["ea"]["via_funds"], name)
    if after < R.ISSUER_MAX or via < R.LOOKTHROUGH_MIN:
        return None
    holders = [
        tick(c, f)
        for f in funds(c, c["after"])
        if profiles.comp_key(c["u"].info[f]) in c["u"].members
    ]
    shares = {"direct": pct(after - via), "via": pct(via), "after": pct(after)}
    text = render("lookthrough", issuer=c["row"]["issuer"], funds=", ".join(holders), **shares)
    return Fact("lookthrough", "increases_concentration", text)


def group(c):
    """R6: доля группы ownership после ≥ 25% и выросла."""
    name, out = issuer_of(c["row"]), []
    for g in c["u"].groups:
        if g["type"] != "ownership" or not name or g["issuer"].casefold() != name.casefold():
            continue
        gid = g["group_id"]
        after, before = c["ea"]["groups"].get(gid, 0.0), c["eb"]["groups"].get(gid, 0.0)
        if after >= R.GROUP_MAX and after > before:
            out.append(
                Fact(
                    "group",
                    "increases_concentration",
                    render("group", after=pct(after), group=g["group_name"]),
                )
            )
    return out


def risk(e: dict) -> dict:
    """Доли факторов риска от вложенной части, без денег: иначе покупка на свои деньги
    не может снизить перекос (объём портфеля не меняется)."""
    invested = 100 - e["factors"].get("cash", 0.0)
    if invested <= 0:
        return {}
    return {f: 100 * v / invested for f, v in e["factors"].items() if f not in R.NOT_RISK}


def skew_up(c):
    """R7: крупнейший фактор после ≥ 40%, и максимум доли вырос на 3 п.п. и больше; или лидер
    тот же, его доля ≥ 50% и выросла на 2 п.п., или стала ≥ 75% и выросла на 1 п.п.

    Сравнивается максимум до и после, а не доля нового лидера: покупка, после которой
    лидер сменился, а максимум упал, перекос снижает, а не усиливает."""
    after, was = risk(c["ea"]), risk(c["eb"])
    top = max(after, key=after.get, default=None)
    if top is None or not was:
        return None
    up = after[top] - was.get(top, 0.0)
    big = top == max(was, key=was.get) and (
        (was[top] >= R.SKEW_HALF and up >= R.SKEW_HALF_STEP)
        or (after[top] >= R.SKEW_MOST and up >= R.SKEW_MOST_STEP)
    )
    if not big and (after[top] < R.SKEW_MAX or after[top] - max(was.values()) < R.SKEW_STEP):
        return None
    before = was.get(top, 0.0)
    text = render("skew_up", factor=factor(top, True), before=pct(before), after=pct(after[top]))
    return Fact("skew_up", "increases_skew", text)


def skew_down(c):
    """R8: крупнейший фактор снизился на 3 п.п. и больше, бумага не ходит с портфелем."""
    before = risk(c["eb"])
    top = max(before, key=before.get, default=None)
    if top is None or c["corr"] is None or c["corr"] > R.REDUCE_MAX_CORR:
        return None
    after = risk(c["ea"]).get(top, 0.0)
    if after - before[top] > -R.SKEW_STEP:
        return None
    text = render("skew_down", factor=factor(top, True), before=pct(before[top]), after=pct(after))
    return Fact("skew_down", "reduces_skew", text)


def new_factor(c):
    """R8: главного фактора бумаги в портфеле не было (< 2%)."""
    own = {f: s for f, s in c["u"].profiles[c["buy"]][0].items() if f not in R.NOT_RISK}
    main = max(own, key=own.get, default=None)
    if main is None or risk(c["eb"]).get(main, 0.0) >= R.NEW_FACTOR:
        return None
    return Fact("new_factor", "adds_factor", render("new_factor", factor=factor(main)))


def shock_cofall(c):
    """R9: в худшие дни рынка corr ≥ 0,8 и вместе падали в ≥ 80% случаев. Вердикт не задаёт."""
    best = strongest_cofall(c)
    if best is None:
        return None
    i, s = best
    names = {"buy": tick(c, c["buy"]), "other": tick(c, i)}
    text = render("shock_cofall", both=s["both_fell_n"], worst=s["worst_n"], **names)
    if episode := worst_episode(c, i):
        text += "; " + episode
    return Fact("shock_cofall", None, text, overlap(c, i, "shock_cofall", s["corr_worst"]))


def strongest_cofall(c) -> tuple[str, dict] | None:
    """Позиция с самой высокой корреляцией в худшие дни среди прошедших пороги R9."""
    best, name = None, issuer_of(c["row"])
    for i in c["before"]:
        same = same_issuer_as(c, i, name)
        both_funds = c["row"]["kind"] == "etf" and c["u"].info[i]["kind"] == "etf"
        if i == c["buy"] or same or both_funds:  # это R4 и R1/R2/близкий фонд
            continue
        s = market.shocks(c["m"], c["buy"], i, c["w"].worst)
        if not s or s["corr_worst"] is None or s["corr_worst"] < R.SHOCK_CORR:
            continue
        if s["both_fell_n"] / s["worst_n"] < R.SHOCK_COFALL:
            continue
        if best is None or s["corr_worst"] > best[1]["corr_worst"]:
            best = (i, s)
    return best


def worst_episode(c, i: str) -> str | None:
    """Эпизод, где покупка и позиция вместе упали сильнее всего: «в марте 2020: −30% и −28%»."""
    falls = []
    for ep, start, end in c["w"].episodes:
        a, b = (market.episode(c["m"], x, start, end)[0] for x in (c["buy"], i))
        if a is not None and b is not None:
            falls.append((a + b, render("episode", name=ep, a=pct(100 * a, 0), b=pct(100 * b, 0))))
    return min(falls)[1] if falls else None


def diversification(c):
    """R10: эквивалент по ценам или по факторам изменился на 0,2 и больше.
    Фонд, который его не меняет, — тоже факт: независимых бумаг не прибавилось (дубль)."""
    kinds = (("prices", "по ценам"), ("factors", "по факторам"))
    pairs = [(name, c["div_b"][k], c["div_a"][k]) for k, name in kinds]
    pairs = [(name, b, a) for name, b, a in pairs if b is not None and a is not None]
    moved = [(name, b, a) for name, b, a in pairs if abs(a - b) >= R.DIVERSIFICATION_STEP]
    shown = moved or (pairs if c["row"]["kind"] == "etf" else [])
    if not shown:
        return None
    parts = "; ".join(f"{name}: {num(b, 1)} → {num(a, 1)}" for name, b, a in shown)
    return Fact("diversification", None, render("diversification", parts=parts))


def rate_cluster(c):
    """Доля портфеля, зависящая от ставки: факторы rate, finance, real_estate и RATE_SENSITIVE."""
    f = c["ea"]["factors"]
    share = sum(f.get(k, 0.0) for k in R.RATE_CLUSTER_FACTORS)
    for iid in set(c["after"]) & set(R.RATE_SENSITIVE):
        prof = c["u"].profiles[iid][0]
        rest = 1 - sum(prof.get(k, 0.0) for k in R.RATE_CLUSTER_FACTORS)  # уже не учтено факторами
        share += 100 * c["after"][iid] / c["total_a"] * rest
    if share < R.RATE_CLUSTER:
        return None
    return Fact("rate_cluster", None, render("rate_cluster", share=pct(share)))


def state_share(c):
    """Доля компаний с госучастием: информационный факт."""
    kinds = {g["group_id"]: g["type"] for g in c["u"].groups}
    share = sum(v for g, v in c["ea"]["groups"].items() if kinds.get(g) == "state_owner")
    if share < R.STATE_SHARE:
        return None
    return Fact("state_share", None, render("state_share", share=pct(share)))


# Порядок важен: сначала правила с вердиктом, затем факты по убыванию важности.
RULES = [
    same_index,
    hidden_duplicate,
    same_instrument,
    same_issuer,
    lookthrough,
    group,
    skew_up,
    skew_down,
    new_factor,
    shock_cofall,
    diversification,
    rate_cluster,
    state_share,
]
