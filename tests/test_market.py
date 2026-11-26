from datetime import date, timedelta

import pytest

from factorminus import db, market, synth

E = synth.EXPECTED


@pytest.fixture(scope="module")
def conn():
    conn = db.connect(":memory:")
    synth.write(conn)
    return conn


@pytest.fixture(scope="module")
def m(conn):
    return market.load(conn, E["market"])


def test_index_twins_correlate(m):
    assert market.pair(m, *E["index_twins"])["corr"] >= E["twin_min_corr"]


def test_tracking_error_separates_twin_from_dividend_fund(m):
    lo, hi = E["twin_te"]
    assert lo <= market.pair(m, "SYN_IDXB", "SYN_IDXA")["te"] <= hi
    divf = market.pair(m, E["dividend_fund"], "SYN_IDXA")
    assert divf["corr"] >= E["dividend_min_corr"] and divf["te"] >= E["dividend_min_te"]


def test_weekend_candles_do_not_change_correlation(conn, m):
    before = market.pair(m, "SYN_IDXA", "SYN_IDXB")["corr"]
    saturdays = [d for d in (date.fromisoformat(x) + timedelta(1) for x in synth.DATES[-300:])
                 if d.weekday() == 5]  # fmt: skip
    rows = [("SYN_IDXB", d.isoformat(), 1, 1, 1, 500.0, 1) for d in saturdays]
    conn.executemany("INSERT INTO candles VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    try:
        after = market.pair(market.load(conn, E["market"]), "SYN_IDXA", "SYN_IDXB")["corr"]
    finally:
        conn.execute("DELETE FROM candles WHERE close = 500.0")
    assert after == pytest.approx(before)


def test_short_history_gives_none(m):
    sid, days = E["short_history"]
    assert market.history(m, sid) == days
    assert market.pair(m, sid, "SYN_IDXA") is None


def test_sber_vtb_counterexample(m):
    worst = market.worst(m)
    s = market.shocks(m, *E["shock_pair"], worst)
    assert s["worst_n"] >= 20 and s["corr_worst"] >= E["shock_corr_min"]
    lo, hi = E["normal_resid_corr"]
    assert lo <= s["resid_normal"] <= hi


def test_oil_tech_fall_together_but_corr_worst_low(m):
    s = market.shocks(m, "SYN_SBER", "SYN_OIL1", market.worst(m))
    assert s["both_fell_n"] / s["worst_n"] >= 0.8 and s["corr_worst"] < 0.8


def test_worst_days_are_five_percent(m):
    worst = market.worst(m)
    assert worst.sum() == pytest.approx(0.05 * (len(m.dates) - 1), abs=1)


def test_episode_returns(m):
    first, last = E["shocks"][0]
    value, reason = market.episode(m, "SYN_SBER", first, last)
    assert value < 0 and reason is None
    assert market.episode(m, "SYN_NEWT", first, last) == (None, "no_history")


@pytest.mark.realdata
def test_real_sber_vtb_feb_2022(real):
    m = market.load(real, "IMOEX_TQBR")
    feb = next(e for e in market.rules.EPISODES if e["id"] == "feb_2022")
    for iid in ("SBER_TQBR", "VTBR_TQBR"):
        assert market.episode(m, iid, feb["start"], feb["end"])[0] < -0.40
    s = market.shocks(m, "SBER_TQBR", "VTBR_TQBR", market.worst(m))
    assert s["both_fell_n"] / s["worst_n"] > 0.8


def equal(*ids):
    return {i: 1.0 for i in ids}


OIL = E["oil"]


@pytest.mark.parametrize(
    "weights, lo, hi",
    [
        (equal("SYN_IDXA", "SYN_IDXB", "SYN_CAPF"), 0, 1.05),
        (equal(*OIL), 0, 1.3),
        (equal("SYN_SBER", "SYN_SBERP"), 0, 1.05),
        (equal("SYN_OIL1", "SYN_SBER", "SYN_MET", "SYN_TECH", "SYN_GOLD", "SYN_OFZ8"), 1.6, 9),
    ],
)
def test_prices_equivalent(m, weights, lo, hi):
    value, _ = market.equivalent(m, weights)
    assert lo <= value <= hi


def test_gold_raises_prices_equivalent(m):
    oil, _ = market.equivalent(m, equal(*OIL))
    mixed, _ = market.equivalent(m, equal(*OIL[:4], "SYN_GOLD"))
    assert mixed >= oil + 0.2


def test_short_history_excluded_from_prices(m):
    value, skipped = market.equivalent(m, equal("SYN_OIL1", "SYN_NEWT"))
    assert skipped == ["SYN_NEWT"] and value == pytest.approx(1.0)
