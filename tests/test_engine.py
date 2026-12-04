import json
import tomllib
from pathlib import Path

import pytest
from conftest import FakeServer, client

from factorminus import db, labeler, synth, wording
from factorminus.contract import buy_request
from factorminus.engine import Engine, fetch_row
from factorminus.mcp import McpError

CASES = tomllib.loads((Path(__file__).parent / "cases.toml").read_text())["case"]


def synth_conn():
    conn = db.connect(":memory:")
    labeler.write_synth(conn)
    return conn


@pytest.fixture(scope="module")
def engine():
    return Engine(synth_conn(), mcp=synth.OfflineMcp())


def ask(engine, portfolio, buy, cash=0, amount=50_000, operation="buy"):
    req = buy_request(portfolio, cash, buy, amount)
    return engine.verdict(req.model_copy(update={"operation": operation}))


def run_case(engine, case):
    """Кейс из cases.toml: (ответ, расхождения с ожиданием)."""
    resp = ask(engine, case["portfolio"], case["buy"], case["cash"], case["amount"])
    want = case.get("verdict", "*")
    problems = []
    if want != "*" and resp.verdict not in ([want] if isinstance(want, str) else want):
        problems.append(f"вердикт {resp.verdict}, ожидался {want}")
    problems += [f"нет флага {f}" for f in case.get("flags", []) if f not in resp.flags]
    said = " ".join([resp.headline, *resp.facts]).lower()
    problems += [f"нет «{t}»" for t in case.get("facts_contain", []) if t.lower() not in said]
    return resp, problems


def test_cases_two_runs(engine):
    for _ in range(2):
        missed = {"control": [], "labeled": []}
        for case in CASES:
            resp, problems = run_case(engine, case)
            assert wording.check(resp) == [], case["id"]
            assert resp.trace.latency_ms < 1000, case["id"]
            if problems:
                missed[case["set"]].append(f"{case['id']}: {problems}")
        assert missed["control"] == []
        assert len(missed["labeled"]) <= 1, missed["labeled"]


def test_empty_portfolio_and_sell_are_no_data(engine):
    assert ask(engine, {}, "SYN_SBER").verdict == "no_data"
    sell = ask(engine, {"SYN_SBER": 100_000}, "SYN_SBER", operation="sell")
    assert sell.verdict == "no_data" and "продажи" in sell.headline


def test_index_cannot_be_bought(engine):
    with pytest.raises(ValueError, match="индекс"):
        ask(engine, {"SYN_SBER": 100_000}, "SYN_MARKET")


def test_government_debt_is_not_concentration(engine):
    resp = ask(engine, {"SYN_OFZ2": 500_000}, "SYN_OFZ8", cash=100_000)
    assert resp.verdict != "increases_concentration" and resp.issuers_after == {}


def test_sber_vtb_verdict(engine):
    """Контрпример эксперта: в обычные дни связь слабая, в шоки — сильная."""
    resp = ask(engine, {"SYN_SBER": 300_000, "SYN_GOLD": 300_000}, "SYN_VTB", cash=400_000)
    assert resp.verdict != "duplicate" and "shock_cofall" in resp.trace.rules_fired
    assert any(o.kind == "shock_cofall" for o in resp.overlaps)


def test_sber_oil_fall_together_but_no_r9(engine):
    resp = ask(engine, {"SYN_SBER": 300_000, "SYN_GOLD": 300_000}, "SYN_OIL1", cash=400_000)
    assert "shock_cofall" not in resp.trace.rules_fired


def test_dividend_fund_is_close_but_not_duplicate(engine):
    resp = ask(engine, {"SYN_IDXA": 900_000}, "SYN_DIVF", cash=100_000)
    assert resp.verdict != "duplicate"
    kinds = [o.kind for o in resp.overlaps if o.instrument_id == "SYN_IDXA"]
    assert "close_fund" in kinds and "hidden_duplicate" not in kinds
    assert resp.verdict == "neutral" and resp.severity == "info"
    assert "близок" in resp.headline and resp.headline not in resp.facts


def test_unsure_duplicate_score_is_neutral_with_low_confidence():
    conn = synth_conn()
    conn.execute(
        "UPDATE laya_labels SET result_json = ? WHERE key = 'SYN_CAPF|SYN_IDXA'",
        (json.dumps({"score": 0.5}),),
    )
    resp = ask(Engine(conn), {"SYN_IDXA": 800_000}, "SYN_CAPF", cash=200_000)
    assert resp.verdict != "duplicate" and "low_confidence" in resp.flags


def test_missing_paper_without_mcp_is_unavailable():
    resp = ask(Engine(synth_conn(), mcp=None), {"SYN_SBER": 100_000}, "SYN_GHOST", cash=100_000)
    assert (resp.verdict, resp.severity) == ("unavailable", "none")


def test_bought_paper_not_in_db_stays_in_portfolio(engine):
    """«Подтвердить покупку» бумаги не из базы: следующий вердикт снова берёт её из MCP."""
    resp = ask(engine, {"SYN_SBER": 100_000, "SYN_GHOST": 50_000}, "SYN_OIL1", cash=50_000)
    assert "preliminary" in resp.flags and resp.factors_after["tech"] > 0
    assert ask(engine, {"SYN_GHOST": 50_000}, "SYN_IPO").verdict == "unavailable"
    with pytest.raises(ValueError, match="SYN_NOPE"):
        ask(engine, {"SYN_NOPE": 50_000}, "SYN_OIL1")


def test_synth_papers_never_reach_real_mcp():
    """С токеном синтетика по-прежнему из офлайн-MCP, реальные бумаги — из настоящего."""

    class Real:
        def call(self, tool, args):
            return {"real": args["instrumentId"]}

    mcp = synth.OfflineMcp(Real())
    resp = ask(Engine(synth_conn(), mcp=mcp), {"SYN_SBER": 100_000}, "SYN_GHOST", cash=100_000)
    assert "preliminary" in resp.flags
    assert mcp.call("invest_get_share", {"instrumentId": "SBER_TQBR"}) == {"real": "SBER_TQBR"}


def test_missing_paper_through_mcp_protocol():
    """Настоящий клиент MCP поверх FakeServer: путь preliminary без сети."""
    card = {"instrument": {"ticker": "SYN_GHOST", "name": "Призрак", "assetUid": "a1"}}
    server = FakeServer(
        {
            "invest_get_share": lambda a: card,
            "invest_get_asset": lambda a: {"asset": {"name": "Призрак", "brand": {"uid": "b1"}}},
            "invest_get_brand": lambda a: {
                "uid": "b1",
                "company": "ПАО Призрак",
                "sector": "energy",
            },
        }
    )
    resp = ask(
        Engine(synth_conn(), mcp=client(server)), {"SYN_SBER": 100_000}, "SYN_GHOST", cash=100_000
    )
    assert {"preliminary", "description_based"} <= set(resp.flags)
    assert resp.factors_after["oil_gas"] == pytest.approx(25)


def test_engine_close_closes_mcp_client():
    mcp = client(FakeServer({}))
    engine = Engine(synth_conn(), mcp=mcp, worlds=(True,))
    engine.close()
    assert mcp.http.is_closed


def test_fetch_row_treats_http_404_as_not_found():
    class Mcp:
        def call(self, tool, args):
            if tool == "invest_get_share":
                raise McpError("HTTP 404")
            return {"instrument": {"ticker": "NEWF"}} if tool == "invest_get_etf" else {}

    assert fetch_row(Mcp(), "NEWF")["kind"] == "etf"


def test_engine_worlds_parameter_limits_loading():
    engine = Engine(synth_conn(), worlds=(True,))
    assert set(engine.worlds) == {True}  # реальный мир не строится


def test_contract_fields(engine):
    resp = ask(engine, {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert resp.contract_version == "1.1" and resp.trace.rules_fired[0] == "same_index"
    assert set(resp.diversification) == {"before", "after"}
    assert resp.data_as_of["index_weights"] == synth.DATES[-1]
    assert resp.trace.latency_ms < 100


def test_hidden_duplicate_does_not_depend_on_which_index_twin_is_held():
    """Фонды одного индекса — одна связь: плохой ряд у одного из них не меняет вердикт."""
    conn = synth_conn()
    noisy = conn.execute(
        "SELECT date, close FROM candles WHERE instrument_id = 'SYN_IDXB'"
    ).fetchall()
    conn.executemany(
        "UPDATE candles SET close = ? WHERE instrument_id = 'SYN_IDXB' AND date = ?",
        [(c * (1.03 if k % 3 else 0.97), d) for k, (d, c) in enumerate(noisy)],
    )
    e = Engine(conn)
    via_a = ask(e, {"SYN_IDXA": 800_000}, "SYN_CAPF", cash=200_000).verdict
    via_b = ask(e, {"SYN_IDXB": 800_000}, "SYN_CAPF", cash=200_000).verdict
    assert via_a == via_b == "duplicate"


def test_fund_without_composition_flags_issuer_verdicts(engine):
    """Сбер внутри активного фонда не виден: нейтральный вердикт без флага вводил бы в заблуждение."""
    resp = ask(engine, {"SYN_DIVF": 500_000, "SYN_SBER": 50_000}, "SYN_SBER", cash=450_000)
    assert "composition_unknown" in resp.flags


def test_fallback_profile_in_portfolio_is_low_confidence(engine):
    resp = ask(engine, {"SYN_CAPF": 300_000}, "SYN_OIL1", cash=300_000)
    assert "low_confidence" in resp.flags


def test_duplicate_fund_shows_unchanged_diversification(engine):
    """Дубль фонда: эквивалент независимых бумаг не растёт, и это факт на плашке."""
    resp = ask(engine, {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert resp.facts == [
        "Эквивалент независимых бумаг по ценам: 1,0 → 1,0; по факторам: 3,5 → 3,5"
    ]
    stock = ask(engine, {"SYN_OIL1": 500_000}, "SYN_OIL2", cash=100_000)
    assert "diversification" not in stock.trace.rules_fired  # у акций — только при изменении


def test_hidden_duplicate_does_not_raise_issuer_diversity(engine):
    """Фонд без состава — не новый эмитент: иначе покупка скрытого дубля «улучшает» диверсификацию."""
    d = ask(engine, {"SYN_IDXA": 800_000}, "SYN_CAPF", cash=200_000).diversification
    assert d["after"].issuers <= d["before"].issuers


def test_same_issuer_pair_gives_no_shock_fact(engine):
    resp = ask(engine, {"SYN_SBER": 300_000, "SYN_GOLD": 300_000}, "SYN_SBERP", cash=400_000)
    assert "same_issuer" in resp.trace.rules_fired and "shock_cofall" not in resp.trace.rules_fired


def test_skew_counts_invested_part_without_cash(engine):
    """Покупка на свои деньги может снизить перекос: доли считаются без денег на счёте."""
    oil = {f"SYN_OIL{i}": 120_000 for i in range(1, 5)}
    resp = ask(engine, {**oil, "SYN_SBER": 300_000}, "SYN_GOLD", cash=220_000)
    assert resp.verdict == "reduces_skew"
    assert "61,5% → 57,8% вложенных средств" in resp.headline


@pytest.mark.parametrize(
    "portfolio, buy, amount, cash",
    [
        (
            {"SYN_OIL1": 200_000, "SYN_SBER": 200_000},
            "SYN_MET",
            300_000,
            600_000,
        ),  # макс. 50% → 42,9%
        ({"SYN_OIL1": 100_000}, "SYN_SBER", 200_000, 900_000),  # нефть 100% → 33%
        ({"SYN_OIL1": 100_000, "SYN_OIL2": 100_000}, "SYN_GOLD", 300_000, 600_000),  # 100% → 40%
    ],
)
def test_buy_that_lowers_the_top_factor_is_not_skew_up(engine, portfolio, buy, amount, cash):
    resp = ask(engine, portfolio, buy, cash=cash, amount=amount)
    assert "skew_up" not in resp.trace.rules_fired and resp.verdict != "increases_skew"
