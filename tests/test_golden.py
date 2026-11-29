"""Слои связей на реальной базе против эталона golden_real.toml (make live)."""

import itertools
import tomllib
from pathlib import Path

import pytest

from factorminus import market
from factorminus.contract import VerdictRequest
from factorminus.engine import Engine

G = tomllib.loads((Path(__file__).parent / "golden_real.toml").read_text())
pytestmark = pytest.mark.realdata


@pytest.fixture(scope="module")
def engine(real):
    return Engine(real)


@pytest.fixture(scope="module")
def u(engine):
    return engine.worlds[False].u


def issuer(u, iid):
    return (u.info[iid]["issuer"] or "").casefold()


def ask(engine, portfolio, buy, cash=300_000):
    positions = [{"instrument_id": i, "value_rub": v} for i, v in portfolio.items()]
    return engine.verdict(VerdictRequest(portfolio={"positions": positions, "cash_rub": cash},
                                         operation="buy", instrument_id=buy, amount_rub=50_000))  # fmt: skip


def test_layer1_issuers(u):
    for group in G["issuer"]["same"]:
        assert len({issuer(u, i) for i in group}) == 1 and issuer(u, group[0]), group
    for a, b in G["issuer"]["different"]:
        assert issuer(u, a) != issuer(u, b), (a, b)


def test_layer2_same_index_is_duplicate(engine, u):
    funds = G["funds"]["same_index"]
    assert len({u.info[f]["index_id"] for f in funds}) == 1
    for a, b in itertools.permutations(funds, 2):
        resp = ask(engine, {a: 700_000}, b)
        assert resp.verdict == "duplicate" and "same_index" in resp.trace.rules_fired, (a, b)


def test_layer2_index_profile_is_weighted_composition(real, u):
    rows = real.execute(
        "SELECT w.weight, b.sector FROM index_weights w "
        "JOIN instruments i ON i.ticker = w.ticker AND i.kind = 'share' "
        "LEFT JOIN brands b ON b.uid = i.brand_uid "
        "WHERE w.index_id = 'IMOEX' AND w.date = (SELECT max(date) FROM index_weights WHERE index_id = 'IMOEX')"
    ).fetchall()  # fmt: skip
    total = real.execute(
        "SELECT sum(weight) FROM index_weights WHERE index_id = 'IMOEX' "
        "AND date = (SELECT max(date) FROM index_weights WHERE index_id = 'IMOEX')"
    ).fetchone()[0]
    oil = sum(w for w, sector in rows if sector == "energy") / total
    profile, source = u.profiles["TMOS_TQBR"]
    assert source == "composition" and profile["oil_gas"] == pytest.approx(oil, abs=0.01)


def test_layer2_active_funds_have_no_composition(engine):
    for fund in G["funds"]["no_composition"]:
        resp = ask(engine, {fund: 500_000, "SBER_TQBR": 200_000}, "SBER_TQBR")
        assert resp.verdict == "increases_concentration", fund
        assert "composition_unknown" in resp.flags, fund


def test_layer3_groups(u):
    members = {}
    for g in u.groups:
        if g["type"] == "ownership":
            members.setdefault(g["group_id"], set()).add(g["issuer"].casefold())
    for gid in ("afk_sistema", "gazprom"):
        assert {issuer(u, i) for i in G["groups"][gid]} <= members[gid], gid
    a, b = (issuer(u, i) for i in G["groups"]["not_one_ownership"])
    assert not any(a in m and b in m for m in members.values())


def test_layer8_factors(u):
    for iid, factor in G["factors"].items():
        profile, _ = u.profiles[iid]
        assert max(profile, key=profile.get) == factor, iid
    assert u.profiles["AFKS_TQBR"][1] == "override"
    known = [
        i for i, r in u.info.items() if r["kind"] == "share" and r["sector"] not in (None, "other")
    ]
    assert [i for i in known if "other" in u.profiles[i][0] and i not in ("AFKS_TQBR",)] == []


def test_layer9_prices(engine, u):
    w = engine.worlds[False]
    for a, b, lo in G["prices"]["min_corr"]:
        assert market.pair(w.m, a, b)["corr"] >= lo, (a, b)
    strong, weak = (
        market.shocks(w.m, a, b, w.worst)["corr_worst"] for a, b in G["prices"]["worst_stronger"]
    )
    assert strong > weak
    shares = sorted(i for i, r in u.info.items() if r["kind"] == "share")
    high = [(a, b) for a, b in itertools.combinations(shares, 2) if issuer(u, a) != issuer(u, b)
            and ((market.pair(w.m, a, b) or {}).get("corr") or 0) >= G["prices"]["max_unlinked_share_corr"]]  # fmt: skip
    assert high == []


def test_one_index_prices_equivalent(engine):
    value, _ = market.equivalent(
        engine.worlds[False].m, {f: 1.0 for f in G["funds"]["same_index"][:3]}
    )
    assert value <= G["prices"]["one_index_prices_max"]


def test_active_fund_verdict_does_not_depend_on_index_fund(engine):
    for active in G["funds"]["active"]:
        verdicts = {ask(engine, {f: 700_000}, active).verdict for f in G["funds"]["same_index"]}
        assert len(verdicts) == 1, (active, verdicts)


def test_close_fund_fact_names_the_fund_whose_numbers_it_shows(engine):
    resp = ask(engine, {"SBMX_TQBR": 400_000, "TMOS_TQBR": 300_000}, "AKME_TQBR")
    close = [f for f in [resp.headline, *resp.facts] if "AKME" in f and "корреляция" in f]
    assert len(close) == 1 and "TMOS" in close[0], resp.facts


def test_issuer_bond_uses_issuer_share_override(u):
    assert u.profiles["RU000A101012_TQCB"][0] == pytest.approx(
        {"rate": 0.5, "telecom": 0.25, "other": 0.25}
    )


def test_layer2_active_funds_with_holdings(engine, u):
    for fund in G["funds"]["with_holdings"]:
        assert u.profiles[fund][1] == "composition", fund
        resp = ask(engine, {fund: 500_000, "SBER_TQBR": 200_000}, "SBER_TQBR")
        assert "composition_unknown" not in resp.flags and resp.data_as_of["fund_holdings"], fund
        assert any("через" in f and fund[:4] in f for f in [resp.headline, *resp.facts]), resp.facts


def test_graph_text_uses_index_twin_for_short_history_fund(engine):
    """AMIX: корреляция с DIVD берётся через фонд на тот же индекс, как в факте close_fund."""
    from factorminus import judge

    fake = judge.FakeJudge("neutral")
    engine.judge = fake
    try:
        ask(engine, {"AMIX_TQBR": 500_000, "SBER_TQBR": 100_000}, "DIVD_TQBR", cash=100_000)
    finally:
        engine.judge = None
    line = next(x for x in fake.texts[-1].splitlines() if x.startswith("- AMIX"))
    assert "корреляция цен 0,95" in line and "пересечение составов" in line, line
