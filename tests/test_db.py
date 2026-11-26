import contextlib

import pytest

from factorminus import db


def test_upsert_rejects_injected_table():
    with contextlib.closing(db.connect(":memory:")) as conn:
        with pytest.raises(ValueError, match="таблицы"):
            db.upsert(conn, "instruments; DROP TABLE instruments", {"id": "X"})
        with pytest.raises(ValueError, match="колонки"):
            db.upsert(conn, "instruments", {"id": "X", "id FROM instruments--": 1})


def test_upsert_keeps_old_value_on_null():
    with contextlib.closing(db.connect(":memory:")) as conn:
        db.upsert(conn, "instruments", {"id": "SBER_TQBR", "name": "Сбербанк", "source": "mcp"})
        db.upsert(conn, "instruments", {"id": "SBER_TQBR", "name": None, "ticker": "SBER",
                                         "source": "mcp"})  # fmt: skip
        row = conn.execute("SELECT name, ticker FROM instruments").fetchone()
        assert (row["name"], row["ticker"]) == ("Сбербанк", "SBER")


def test_index_members_match_only_shares():
    with contextlib.closing(db.connect(":memory:")) as conn:
        for iid, kind in (("X_TQBR", "share"), ("X_TQTF", "etf"), ("X_TQCB", "bond")):
            db.upsert(
                conn, "instruments", {"id": iid, "ticker": "X", "kind": kind, "source": "mcp"}
            )
        conn.execute("INSERT INTO index_weights VALUES ('IMOEX', '2026-11-25', 'X', 100.0)")
        assert db.index_members(conn, "IMOEX") == ("2026-11-25", [("X_TQBR", "X", 100.0)])
