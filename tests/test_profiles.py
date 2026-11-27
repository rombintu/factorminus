import pytest

from factorminus import db, labeler, profiles, synth

E = synth.EXPECTED


def synth_db(labels=True):
    conn = db.connect(":memory:")
    synth.write(conn)
    if labels:
        labeler.label_all(conn, labeler.FakeLabeler(), synth=True)
    return conn


@pytest.fixture(scope="module")
def u():
    return profiles.load(synth_db(), synth=True)


def test_lookthrough_issuer_share(u):
    e = profiles.exposures(u, {"SYN_IDXA": 600_000, "SYN_SBER": 100_000}, cash=300_000)
    # 10% напрямую + 60% фонда × (SYN_SBER 15 + SYN_SBERP 2) / 100 веса индекса
    assert e["issuers"]["ПАО Синтбанк"] == pytest.approx(10 + 60 * (15 + 2) / 100)
    assert e["via_funds"]["ПАО Синтбанк"] == pytest.approx(60 * 17 / 100)


def test_government_debt_is_rate_not_issuer(u):
    e = profiles.exposures(u, {"SYN_OFZ2": 300_000, "SYN_OFZ8": 300_000}, cash=400_000)
    assert e["issuers"] == {} and e["factors"]["rate"] == pytest.approx(60)


def test_every_profile_sums_to_one(u):
    for iid, (profile, source) in u.profiles.items():
        assert sum(profile.values()) == pytest.approx(1), (iid, source)


def test_index_fund_profile_from_composition(u):
    profile, source = u.profiles["SYN_IDXA"]
    assert source == "composition"
    assert profile["oil_gas"] == pytest.approx(0.40) and profile["finance"] == pytest.approx(0.22)


def test_fund_without_label_is_fallback():
    u = profiles.load(synth_db(labels=False), synth=True)
    assert u.profiles["SYN_DIVF"] == ({"other": 1.0}, "fallback")
    labelled = profiles.load(synth_db(), synth=True)
    assert labelled.profiles["SYN_DIVF"] == ({"oil_gas": 0.5, "finance": 0.5}, "laya")


def test_index_part_outside_universe_goes_to_other():
    conn = synth_db()
    conn.execute("DELETE FROM instruments WHERE id = 'SYN_TECH'")
    u = profiles.load(conn, synth=True)
    _, parts = u.members["SYNIDX"]
    assert sum(parts.values()) == pytest.approx(1) and parts[profiles.INDEX_REST] == pytest.approx(
        0.12
    )
    assert u.profiles["SYN_IDXA"][0]["other"] == pytest.approx(0.08 + 0.12)


def test_group_share_sums_issuers(u):
    e = profiles.exposures(u, {"SYN_HOLD": 150_000, "SYN_HTELB": 100_000}, cash=750_000)
    assert e["groups"]["syn_hold"] == pytest.approx(25)


def test_corp_bond_is_half_rate_half_issuer_sector(u):
    assert u.profiles["SYN_HTELB"] == ({"rate": 0.5, "telecom": 0.5}, "role")


def equal(*ids):
    return {i: 100_000 for i in ids}


@pytest.mark.parametrize(
    "ids, factors, issuers",
    [
        (E["oil"], 1.0, 5.0),
        (["SYN_SBER", "SYN_SBERP"], 1.0, 1.0),
        (["SYN_OIL1", "SYN_SBER", "SYN_MET", "SYN_TECH", "SYN_GOLD", "SYN_OFZ8"], 6.0, 6.0),
    ],
)
def test_diversification_by_factors_and_issuers(u, ids, factors, issuers):
    d = profiles.diversity(profiles.exposures(u, equal(*ids), cash=50_000))
    assert d == {"factors": pytest.approx(factors), "issuers": pytest.approx(issuers)}


CAPF_HOLDINGS = [  # тестовый состав активного фонда: две бумаги, золото и остаток
    {
        "fund_id": "SYN_CAPF",
        "ticker": "SYN_SBER",
        "weight": "40",
        "as_of": "2026-11-01",
        "source": "тест",
    },
    {
        "fund_id": "SYN_CAPF",
        "ticker": "SYN_OIL1",
        "weight": "30",
        "as_of": "2026-11-01",
        "source": "тест",
    },
    {
        "fund_id": "SYN_CAPF",
        "ticker": "@gold",
        "weight": "20",
        "as_of": "2026-11-01",
        "source": "тест",
    },
]


@pytest.fixture
def with_holdings(monkeypatch):
    real = profiles.read_csv
    monkeypatch.setattr(profiles, "read_csv",
                        lambda name: CAPF_HOLDINGS if name == "fund_holdings.csv" else real(name))  # fmt: skip
    return profiles.load(synth_db(), synth=True)


def test_active_fund_profile_and_issuers_from_holdings(with_holdings):
    u = with_holdings
    profile, source = u.profiles["SYN_CAPF"]
    assert source == "composition"
    assert profile == pytest.approx({"finance": 0.4, "oil_gas": 0.3, "gold": 0.2, "other": 0.1})
    e = profiles.exposures(u, {"SYN_CAPF": 500_000}, cash=500_000)
    assert e["issuers"]["ПАО Синтбанк"] == pytest.approx(20) and e["unknown"] == []
    assert u.members["SYN_CAPF"][0] == "2026-11-01"
