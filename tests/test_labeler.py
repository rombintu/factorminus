from factorminus import db, labeler, synth

FAKE = labeler.FakeLabeler()


def test_fake_duplicate_score():
    index_a = "Биржевой фонд повторяет индекс SYNIDX"
    index_b = "Фонд отслеживает индекс Синт-биржи"
    assert FAKE.duplicate_score(index_a, index_b) >= 0.8
    assert FAKE.duplicate_score(index_a, "Активный фонд дивидендных акций") < 0.35
    assert FAKE.duplicate_score(index_a, "Фонд вкладывает в акции крупнейших компаний") is None


def test_fake_factor_profile():
    profile, confidence = FAKE.factor_profile("Активный фонд: нефтяные компании и банки.")
    assert profile == {"oil_gas": 0.5, "finance": 0.5} and 0 < confidence <= 1
    assert FAKE.factor_profile("Фонд вкладывает в акции крупнейших компаний") is None


def test_label_all_relabels_only_changed_texts():
    conn = db.connect(":memory:")
    synth.write(conn)
    conn.execute(
        "INSERT INTO instruments (id, kind, role, source) VALUES ('AKME_TQBR', 'etf', 'active_fund', 'mcp')"
    )
    first = labeler.label_all(conn, FAKE, synth=True)
    assert first["factor"] >= 2 and first["duplicate"] >= 10
    assert labeler.label_all(conn, FAKE, synth=True) == {"factor": 0, "duplicate": 0}
    conn.execute("UPDATE brands SET description = 'Фонд золота' WHERE uid = 'SYN_BRAND_DIVF'")
    again = labeler.label_all(conn, FAKE, synth=True)
    assert again["factor"] == 1 and again["duplicate"] >= 1
    stored = db.labels(conn)
    assert stored[("factor", "SYN_DIVF")]["profile"] == {"gold": 1.0}
    assert ("factor", "AKME_TQBR") not in stored  # фейковые метки не попадают на реальные бумаги
