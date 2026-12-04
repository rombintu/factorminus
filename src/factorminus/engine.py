"""Движок вердикта: портфель и покупка → факты правил R1–R10 → ответ по контракту 1.1."""

import sys
import time
import tomllib
from datetime import date
from pathlib import Path
from typing import NamedTuple

import httpx

from . import config, db, judge, market, profiles, rules, synth, texts
from .facts import RULES, issuer_of
from .contract import VerdictRequest, VerdictResponse
from .mcp import Mcp, McpError

PRIORITY = ["duplicate", "increases_concentration", "increases_skew", "reduces_skew", "adds_factor"]
SEVERITY = {v: "warning" for v in judge.WARNINGS} | {v: "positive" for v in judge.POSITIVE}
# Бумага не из базы: вид карточки MCP → роль; порядок — порядок поиска карточки.
ROLE_OF_KIND = {"share": "share", "etf": "active_fund", "bond": "corp_bond"}
DEMO = Path(__file__).with_name("demo.toml")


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
        episodes = rules.EPISODES
    u = profiles.load(conn, synth_flag)
    return World(u, m, market.worst(m), episodes, db.labels(conn))


class Engine:
    """Создаётся один раз: ряды, профили, составы, группы и метки laya в памяти."""

    def __init__(self, conn, mcp=None, judge=None, worlds=(True, False)):
        """worlds — какие миры грузить: True — синтетика, False — реальная база."""
        self.mcp, self.judge = mcp, judge  # judge=None — решают правила
        self.indexes = {r[0] for r in conn.execute("SELECT id FROM instruments WHERE kind='index'")}
        self.worlds = {}
        for flag, index_id in ((True, "SYNIDX"), (False, "IMOEX")):
            if flag in worlds and (market_id := db.market_id(conn, index_id)):
                self.worlds[flag] = load_world(conn, flag, market_id)

    def close(self) -> None:
        """Закрывает MCP-клиент; у офлайн-MCP синтетики закрывать нечего."""
        if close := getattr(self.mcp, "close", None):
            close()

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
        u, extra = w.u, set()
        for i in sorted(set(positions) - set(u.info)):  # куплена раньше по данным MCP
            if (u := self.preliminary(i, u, w.labels)) is None:
                raise ValueError(f"бумаг портфеля нет в базе: {i}")
            extra = {"preliminary"}
        if iid not in u.info:
            if (u := self.preliminary(iid, u, w.labels)) is None:
                return simple("unavailable", "unavailable")
            extra = {"preliminary", "description_based"}
        judge_ = None if extra else self.judge  # бумаги не из базы в обучении судьи не было
        return assemble(context(w._replace(u=u), req, positions), extra, judge_)

    def preliminary(self, iid: str, u: profiles.Universe, labels: dict):
        """Бумаги нет в базе: карточка, актив и бренд из MCP. None — MCP недоступен.
        Ручные профили и метки описаний — как при загрузке базы."""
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


def make_engine(conn, worlds=(True, False)) -> Engine:
    """Движок для CLI и API. MCP для бумаг не из базы: синтетика — офлайн-MCP,
    реальные бумаги — настоящий MCP при токене и реальной базе."""
    real = None
    if False in worlds and config.get("TINVEST_TOKEN"):
        real = Mcp(config.token(), config.mcp_url())
    mcp = synth.OfflineMcp(real) if True in worlds else real
    engine = Engine(conn, mcp=mcp, judge=open_judge(), worlds=worlds)
    if False in worlds and False not in engine.worlds:
        note = "Реальной базы нет, только синтетика: make data (нужен TINVEST_TOKEN в .env)"
        print(note, file=sys.stderr)
    return engine


def open_judge() -> judge.LayaJudge | None:
    """laya грузится сразу; не установлена, нет голов или упала при загрузке — решают правила."""
    note = "ИИ-судья не подключён (uv sync --extra ml, fm judge train)"
    j = judge.LayaJudge() if judge.available() else None
    try:
        if j:
            j.load()
    except Exception as e:  # сбой laya не должен останавливать сервис
        note, j = f"ИИ-судья не загрузился ({type(e).__name__}: {e})", None
    if j is None:
        print(f"{note}: вердикт по правилам", file=sys.stderr)
    return j


def fetch_row(mcp, iid: str) -> dict:
    for kind in ROLE_OF_KIND:
        try:
            args = {"instrumentId": iid, "idType": "INSTRUMENT_ID_TYPE_ID"}
            card = mcp.call(f"invest_get_{kind}", args)
            break
        except McpError as e:
            text = str(e).lower()
            if "not found" not in text and "http 404" not in text:
                raise  # другая ошибка, а не «бумаги нет»
    else:
        raise McpError(f"{iid}: не найдена ни как акция, ни как фонд, ни как облигация")
    inst = card.get("instrument", card)
    uid = inst.get("assetUid")
    asset = mcp.call("invest_get_asset", {"id": uid}).get("asset", {}) if uid else {}
    uid = (asset.get("brand") or {}).get("uid")
    brand = mcp.call("invest_get_brand", {"id": uid}) if uid else {}
    brand = brand.get("brand", brand)
    return {
        "id": iid,
        "ticker": inst.get("ticker"),
        "kind": kind,
        "role": ROLE_OF_KIND[kind],
        "index_id": None,
        "name": inst.get("name"),
        "asset_name": asset.get("name"),
        "issuer": brand.get("company") if kind != "etf" else None,
        "sector": brand.get("sector") or None,
        "company": brand.get("company"),
        "description": brand.get("description"),
        "brand": brand.get("name"),
    }


def simple(verdict: str, key: str) -> VerdictResponse:
    return VerdictResponse(
        verdict=verdict,
        severity="none",
        headline=texts.T[key],
        trace={"echelon": "rules", "latency_ms": 0},
    )


def context(w: World, req: VerdictRequest, before: dict) -> dict:
    iid, amount, cash = req.instrument_id, req.amount_rub, req.portfolio.cash_rub
    after = {**before, iid: before.get(iid, 0.0) + amount}
    cash_after = max(0.0, cash - amount)  # денег не хватило — считаем, что портфель пополнили
    eb, ea = profiles.exposures(w.u, before, cash), profiles.exposures(w.u, after, cash_after)
    return {
        "w": w,
        "u": w.u,
        "m": w.m,
        "buy": iid,
        "row": w.u.info[iid],
        "before": before,
        "after": after,
        "cash": cash,
        "amount": amount,
        "total_a": sum(after.values()) + cash_after,
        "eb": eb,
        "ea": ea,
        "div_b": diversity(w.m, eb, before),
        "div_a": diversity(w.m, ea, after),
        "corr": market.portfolio_corr(w.m, before, iid) if before else None,
    }


def diversity(m, e: dict, positions: dict) -> dict:
    d = profiles.diversity(e) if positions else {"factors": None, "issuers": None}
    return {**d, "prices": market.equivalent(m, positions)[0] if positions else None}


def ask(judge_, c: dict) -> judge.Judgement | None:
    """Ответ судьи по тексту графа; при любом сбое laya — None, решают правила."""
    if judge_ is None:
        return None
    try:
        return judge_.judge(judge.graph_text(c))
    except Exception as e:  # сбой laya не должен терять вердикт
        print(
            f"ИИ-судья недоступен ({type(e).__name__}: {e}): вердикт по правилам", file=sys.stderr
        )
        return None


def order(f, verdict: str) -> tuple:
    """Порядок фактов: факты вердикта (пограничный — за обычным), затем прочие с вердиктом и без."""
    return (
        verdict not in (f.verdict, f.gray),
        f.verdict is None,
        PRIORITY.index(f.verdict or "duplicate"),
    )


def wording(found: list, verdict: str, echelon: str, j) -> tuple[str, list, str]:
    """(заголовок, факты, severity) плашки — только тексты фактов кода."""
    shown = [f.text for f in sorted(found, key=lambda f: order(f, verdict)) if f.text]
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
    return headline, facts, severity


def assemble(c: dict, flags: set, judge_=None) -> VerdictResponse:
    found = []
    for rule in RULES:
        out = rule(c)
        if isinstance(out, list):
            found += out
        elif out:
            found.append(out)
    fired = sorted((f for f in found if f.verdict), key=lambda f: PRIORITY.index(f.verdict))
    j = ask(judge_, c)
    by_rules = fired[0].verdict if fired else "neutral"
    gray = {f.gray for f in found if f.gray}
    verdict, echelon = judge.decide(by_rules, {f.verdict for f in fired}, gray, j)
    headline, facts, severity = wording(found, verdict, echelon, j)
    flags = flags | {f.flag for f in found if f.flag} | flags_of(c, verdict)
    eb, ea = c["eb"], c["ea"]
    trace = {"echelon": echelon, "rules_fired": list(dict.fromkeys(f.rule for f in found))}
    trace |= {"laya_used": j is not None, "route": j.route if j else None, "latency_ms": 0}
    return VerdictResponse(
        verdict=verdict,
        severity=severity,
        headline=headline,
        facts=facts,
        overlaps=[f.overlap for f in found if f.overlap],
        factors_before=percents(eb["factors"], True),
        factors_after=percents(ea["factors"], True),
        issuers_before=percents(eb["issuers"]),
        issuers_after=percents(ea["issuers"]),
        correlation_to_portfolio=None if c["corr"] is None else round(c["corr"], 2),
        diversification={"before": rounded(c["div_b"]), "after": rounded(c["div_a"])},
        flags=sorted(flags),
        data_as_of=as_of(c),
        trace=trace,
    )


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
    keys = {
        profiles.comp_key(u.info[i])
        for i in c["after"]
        if u.info[i]["kind"] == "etf"
        and (index is None or (u.info[i]["role"] == "index_fund") == index)
    }
    return [u.members[k][0] for k in keys if k in u.members]


def as_of(c: dict) -> dict:
    idx, own = weight_dates(c, True), weight_dates(c, False)
    return {
        "candles": str(c["m"].dates[-1]),
        "index_weights": max(idx) if idx else None,
        "fund_holdings": max(own) if own else None,
    }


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


def demos() -> list[dict]:
    """Демо-портфели: имя, набор (synth или real), портфель, деньги, шаги и ожидания."""
    return tomllib.loads(DEMO.read_text())["demo"]
