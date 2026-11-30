"""Движок вердикта: портфель и покупка → факты правил R1–R10 → ответ по контракту 1.1."""

import sys
import time
from datetime import date
from typing import NamedTuple

import httpx

from . import db, judge, market, profiles, rules, synth, texts
from .facts import RULES, issuer_of
from .contract import VerdictRequest, VerdictResponse
from .mcp import McpError

PRIORITY = ["duplicate", "increases_concentration", "increases_skew", "reduces_skew", "adds_factor"]
SEVERITY = {"duplicate": "warning", "increases_concentration": "warning",
            "increases_skew": "warning", "reduces_skew": "positive", "adds_factor": "positive"}  # fmt: skip
CARD_TOOLS = {"share": "invest_get_share", "etf": "invest_get_etf", "bond": "invest_get_bond"}
ROLE_OF_KIND = {"share": "share", "etf": "active_fund", "bond": "corp_bond"}


class World(NamedTuple):
    u: profiles.Universe
    m: market.Market
    worst: object  # маска худших дней рынка
    episodes: list  # [(название, начало, конец)]
    labels: dict


def load_world(conn, synth_flag: bool, market_id: str) -> World:
    m = market.load(conn, market_id)
    if synth_flag:
        names = [f"в шоке {k}" for k in range(1, len(synth.EXPECTED["shocks"]) + 1)]
        episodes = [(n, a, b) for n, (a, b) in zip(names, synth.EXPECTED["shocks"])]
    else:
        episodes = [(rules.EPISODE_NAMES[e["id"]], e["start"], e["end"]) for e in rules.EPISODES]
    u = profiles.load(conn, synth_flag)
    return World(u, m, market.worst(m), episodes, db.labels(conn))


class Engine:
    """Создаётся один раз: ряды, профили, составы, группы и метки laya в памяти."""

    def __init__(self, conn, mcp=None, judge=None, worlds=(True, False)):
        self.mcp, self.judge = mcp, judge  # judge=None — решают правила
        self.indexes = {r[0] for r in conn.execute("SELECT id FROM instruments WHERE kind='index'")}
        self.worlds = {}
        for flag, index_id in ((True, "SYNIDX"), (False, "IMOEX")):
            if flag in worlds and (market_id := db.market_id(conn, index_id)):
                self.worlds[flag] = load_world(conn, flag, market_id)

    def close(self):
        if self.mcp is not None and hasattr(self.mcp, "close"):
            self.mcp.close()

    def verdict(self, req: VerdictRequest) -> VerdictResponse:
        started = time.perf_counter()
        resp = self._verdict(req)
        resp.trace.latency_ms = round((time.perf_counter() - started) * 1000, 1)
        return resp

    def _verdict(self, req: VerdictRequest) -> VerdictResponse:
        iid = req.instrument_id
        if iid in self.indexes:
            raise ValueError(f"{iid} — индекс: купить можно только фонд на него")
        positions = {}
        for p in req.portfolio.positions:
            positions[p.instrument_id] = positions.get(p.instrument_id, 0.0) + p.value_rub
        positions = {k: v for k, v in positions.items() if v > 0}
        if req.operation == "sell":
            return simple("no_data", "sell")
        if not positions and not req.portfolio.cash_rub:
            return simple("no_data", "empty")
        w = self.worlds.get(iid.startswith("SYN_"))
        if w is None:
            return simple("unavailable", "unavailable")
        missing = sorted(set(positions) - set(w.u.info))
        if missing:
            raise ValueError(f"бумаг портфеля нет в базе: {', '.join(missing)}")
        u, extra = w.u, set()
        if iid not in u.info:
            u = self.preliminary(iid, u, w.labels)
            if u is None:
                return simple("unavailable", "unavailable")
            extra = {"preliminary", "description_based"}
        ai = None if extra else self.judge  # бумаги не из базы в обучении судьи не было
        return assemble(context(w._replace(u=u), req, positions), extra, ai)

    def preliminary(self, iid: str, u: profiles.Universe, labels: dict):
        """Бумаги нет в базе: карточка, актив и бренд из MCP. None — MCP недоступен.

        Ручные профили (overrides.csv) и метки laya применяются как при обычной загрузке."""
        if self.mcp is None:
            return None
        try:
            row = fetch_row(self.mcp, iid)
        except (McpError, httpx.HTTPError, KeyError) as e:
            print(f"MCP недоступен для {iid}: {e}", file=sys.stderr)
            return None
        profile, source = profiles.profile(row, u.info, u.members, u.overrides, labels)
        info, prof = {**u.info, iid: row}, {**u.profiles, iid: (profile, source)}
        return u._replace(info=info, profiles=prof)

    def short_history(self, ids, synth_flag: bool) -> list[str]:
        m = self.worlds[synth_flag].m
        return [i for i in ids if market.history(m, i) < rules.MIN_COMMON]


def fetch_row(mcp, iid: str) -> dict:
    for kind, tool in CARD_TOOLS.items():
        try:
            card = mcp.call(tool, {"instrumentId": iid, "idType": "INSTRUMENT_ID_TYPE_ID"})
            break
        except McpError as e:
            low = str(e).lower()
            if "not found" not in low and "http 404" not in low:
                raise  # другая ошибка — не «бумаги нет», её нельзя глушить
    else:
        raise McpError(f"{iid}: не найдена ни как акция, ни как фонд, ни как облигация")
    inst = card.get("instrument", card)
    uid = inst.get("assetUid")
    asset = mcp.call("invest_get_asset", {"id": uid}).get("asset", {}) if uid else {}
    uid = (asset.get("brand") or {}).get("uid")
    brand = mcp.call("invest_get_brand", {"id": uid}) if uid else {}
    brand = brand.get("brand", brand)
    return {"id": iid, "ticker": inst.get("ticker"), "kind": kind, "role": ROLE_OF_KIND[kind],
            "index_id": None, "name": inst.get("name"), "asset_name": asset.get("name"),
            "issuer": brand.get("company") if kind != "etf" else None,
            "sector": brand.get("sector") or None, "company": brand.get("company"),
            "description": brand.get("description"), "brand": brand.get("name")}  # fmt: skip


def simple(verdict: str, key: str) -> VerdictResponse:
    return VerdictResponse(verdict=verdict, severity="none", headline=texts.T[key],
                           trace={"echelon": "rules", "latency_ms": 0})  # fmt: skip


def context(w: World, req: VerdictRequest, before: dict) -> dict:
    iid, amount, cash = req.instrument_id, req.amount_rub, req.portfolio.cash_rub
    after = {**before, iid: before.get(iid, 0.0) + amount}
    cash_after = max(0.0, cash - amount)  # денег не хватило — считаем, что портфель пополнили
    eb, ea = profiles.exposures(w.u, before, cash), profiles.exposures(w.u, after, cash_after)
    return {"w": w, "u": w.u, "m": w.m, "buy": iid, "row": w.u.info[iid], "before": before,
            "after": after, "cash": cash, "amount": amount, "total_a": sum(after.values()) + cash_after, "eb": eb, "ea": ea, "div_b": diversity(w.m, eb, before),
            "div_a": diversity(w.m, ea, after),
            "corr": market.portfolio_corr(w.m, before, iid) if before else None}  # fmt: skip


def diversity(m, e: dict, positions: dict) -> dict:
    d = profiles.diversity(e) if positions else {"factors": None, "issuers": None}
    return {**d, "prices": market.equivalent(m, positions)[0] if positions else None}


def assemble(c: dict, flags: set, ai=None) -> VerdictResponse:
    found = []
    for rule in RULES:
        out = rule(c)
        found += out if isinstance(out, list) else [out] if out else []
    fired = sorted((f for f in found if f.verdict), key=lambda f: PRIORITY.index(f.verdict))
    try:
        j = ai.judge(judge.graph_text(c)) if ai else None
    except Exception as e:  # noqa: BLE001 — любой сбой laya: решают правила, вердикт не теряется
        print(
            f"ИИ-судья недоступен ({type(e).__name__}: {e}): вердикт по правилам", file=sys.stderr
        )
        j, ai = None, None
    gray = {f.gray for f in found if f.gray}
    verdict, echelon = judge.decide(
        fired[0].verdict if fired else "neutral", {f.verdict for f in fired}, gray, j
    )
    # факты вердикта первыми (пограничный — за обычным), затем прочие факты с вердиктом и без
    shown = [f.text for f in sorted(found, key=lambda f: (verdict not in (f.verdict, f.gray),
             f.verdict is None, PRIORITY.index(f.verdict or "duplicate"))) if f.text]  # fmt: skip
    close = [f.text for f in found if f.rule == "close_fund" or f.gray]
    severity = SEVERITY.get(verdict, "info" if close else "none")
    if verdict == "neutral" and close:  # заголовок не спорит с пограничным фактом
        headline, facts = close[0], [t for t in shown if t != close[0]][: rules.MAX_FACTS - 1]
    elif verdict == "neutral":
        headline, facts = texts.T["neutral"], shown[: rules.MAX_FACTS - 1]
    else:
        headline, facts = shown[0], shown[1 : rules.MAX_FACTS]
    if echelon == "laya_review":  # серая зона: laya за предупреждение, но не уверена
        facts = [texts.T[f"unsure_{j.verdict}"], *facts][: rules.MAX_FACTS - 1]
    flags = flags | {f.flag for f in found if f.flag} | flags_of(c, verdict)
    eb, ea = c["eb"], c["ea"]
    return VerdictResponse(
        verdict=verdict, severity=severity, headline=headline, facts=facts,
        overlaps=[f.overlap for f in found if f.overlap],
        factors_before=percents(eb["factors"], True), factors_after=percents(ea["factors"], True),
        issuers_before=percents(eb["issuers"]), issuers_after=percents(ea["issuers"]),
        correlation_to_portfolio=None if c["corr"] is None else round(c["corr"], 2),
        diversification={"before": rounded(c["div_b"]), "after": rounded(c["div_a"])},
        flags=sorted(flags), data_as_of=as_of(c),
        trace={"echelon": echelon, "rules_fired": list(dict.fromkeys(f.rule for f in found)),
               "laya_used": j is not None, "route": j.route if j else None,
               "latency_ms": 0},
    )  # fmt: skip


def flags_of(c: dict, verdict: str) -> set:
    flags = set()
    if market.history(c["m"], c["buy"]) < rules.MIN_COMMON:
        flags.add("description_based")
    if any(c["u"].profiles[i][1] == "fallback" for i in c["after"]):
        flags.add("low_confidence")  # профиль покупки или позиции портфеля неизвестен
    if c["ea"]["unknown"] and (verdict == "increases_concentration" or issuer_of(c["row"])):
        flags.add("composition_unknown")
    last = date.fromisoformat(c["m"].dates[-1])
    for day in weight_dates(c):
        if (last - date.fromisoformat(day)).days > rules.STALE_DAYS:
            flags.add("index_weights_stale")
    return flags


def weight_dates(c: dict, index: bool | None = None) -> list[str]:
    """Даты составов фондов портфеля после покупки: index=True — веса индексов,
    False — раскрытие УК (fund_holdings.csv), None — все."""
    u = c["u"]
    keys = {profiles.comp_key(u.info[i]) for i in c["after"] if u.info[i]["kind"] == "etf"
            and (index is None or (u.info[i]["role"] == "index_fund") == index)}  # fmt: skip
    return [u.members[k][0] for k in keys if k in u.members]


def as_of(c: dict) -> dict:
    idx, own = weight_dates(c, True), weight_dates(c, False)
    return {"candles": str(c["m"].dates[-1]), "index_weights": max(idx) if idx else None,
            "fund_holdings": max(own) if own else None}  # fmt: skip


def percents(shares: dict, to_100: bool = False) -> dict:
    """Доли с одним знаком; у факторов остаток округления уходит в крупнейшую долю."""
    out = {k: round(v, 1) for k, v in sorted(shares.items(), key=lambda kv: -kv[1]) if v >= 0.05}
    if to_100 and out:
        top = next(iter(out))
        out[top] = round(out[top] + 100 - sum(out.values()), 1)
    return out


def rounded(d: dict) -> dict:
    return {k: None if v is None else round(v, 1) for k, v in d.items()}


def expected(want, judged: bool):
    """Ожидание шага демо: в серой зоне {rules, human} — без судьи правила, с судьёй человек."""
    return (want["human"] if judged else want["rules"]) if isinstance(want, dict) else want


def run_case(engine: Engine, case: dict):
    """Прогнать кейс из tests/cases.toml: (ответ, список расхождений с ожиданием).
    В серой зоне без судьи ожидание — rules_verdict, с судьёй — метка человека verdict."""
    positions = [{"instrument_id": i, "value_rub": v} for i, v in case["portfolio"].items()]
    req = VerdictRequest(portfolio={"positions": positions, "cash_rub": case["cash"]},
                         operation="buy", instrument_id=case["buy"], amount_rub=case["amount"])  # fmt: skip
    resp = engine.verdict(req)
    want = (
        case.get("verdict", "*")
        if engine.judge
        else case.get("rules_verdict", case.get("verdict", "*"))
    )
    problems = []
    if want != "*" and resp.verdict not in ([want] if isinstance(want, str) else want):
        problems.append(f"вердикт {resp.verdict}, ожидался {want}")
    problems += [f"нет флага {f}" for f in case.get("flags", []) if f not in resp.flags]
    said = " ".join([resp.headline, *resp.facts]).lower()
    problems += [
        f"нет текста «{t}»" for t in case.get("facts_contain", []) if t.lower() not in said
    ]
    return resp, problems
