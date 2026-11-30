from factorminus import db, labeler, synth


def test_duplicate_score_and_factor_profile():
    index_a = "Биржевой фонд повторяет индекс SYNIDX"
    assert labeler.duplicate_score(index_a, "Фонд отслеживает индекс Синт-биржи") >= 0.8
    assert labeler.duplicate_score(index_a, "Активный фонд дивидендных акций") < 0.35
    assert labeler.duplicate_score(index_a, "Фонд вкладывает в акции компаний") is None
    found = labeler.factor_profile("Активный фонд: нефтяные компании и банки.")
    assert found == {"profile": {"oil_gas": 0.5, "finance": 0.5}, "confidence": 0.9}
    assert labeler.factor_profile("Фонд вкладывает в акции компаний") == {"profile": None}


def test_label_all_relabels_only_changed_texts():
    conn = db.connect(":memory:")
    synth.write(conn)
    sql = "INSERT INTO instruments (id, kind, role, source) VALUES (?, 'etf', 'active_fund', 'mcp')"
    conn.execute(sql, ("AKME_TQBR",))
    first = labeler.label_all(conn, synth_flag=True)
    assert first["factor"] >= 2 and first["duplicate"] >= 10
    assert labeler.label_all(conn, synth_flag=True) == {"factor": 0, "duplicate": 0}
    conn.execute("UPDATE brands SET description = 'Фонд золота' WHERE uid = 'SYN_BRAND_DIVF'")
    again = labeler.label_all(conn, synth_flag=True)
    assert again["factor"] == 1 and again["duplicate"] >= 1
    stored = db.labels(conn)
    assert stored[("factor", "SYN_DIVF")]["profile"] == {"gold": 1.0}
    assert ("factor", "AKME_TQBR") not in stored  # синтетические метки не попадают на реальные
