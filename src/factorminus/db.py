"""SQLite: одна база data/fm.sqlite, реальные и синтетические данные в одних таблицах."""

import json
import re
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")
# Имена таблиц и колонок подставляются в SQL из словарей; защита от инъекции.
IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def check_identifier(name: str, what: str = "идентификатор") -> str:
    if not IDENTIFIER.match(name):
        raise ValueError(f"недопустимое имя {what}: {name!r}")
    return name


def connect(path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    return conn


def upsert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    check_identifier(table, "таблицы")
    for col in row:
        check_identifier(col, "колонки")
    cols = ", ".join(row)
    marks = ", ".join("?" * len(row))
    # Пустое новое значение не затирает старое: uid и ставки риска приходят отдельным вызовом.
    keep = ", ".join(f"{c} = coalesce(excluded.{c}, {c})" for c in row)
    sql = f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT DO UPDATE SET {keep}"
    conn.execute(sql, list(row.values()))


def market_id(conn: sqlite3.Connection, index_id: str) -> str | None:
    """Рынок для индекса: строка instruments с kind='index' и этим index_id."""
    sql = "SELECT id FROM instruments WHERE kind = 'index' AND index_id = ?"
    row = conn.execute(sql, (index_id,)).fetchone()
    return row[0] if row else None


def index_members(conn: sqlite3.Connection, index_id: str) -> tuple[str | None, list[tuple]]:
    """Веса на последнюю дату: (дата, [(instrument_id или None, ticker, weight)]).

    Вес сопоставляется с акцией по instruments.ticker; бумаги нет во вселенной — None.
    """
    day = conn.execute(
        "SELECT max(date) FROM index_weights WHERE index_id = ?", (index_id,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT i.id, w.ticker, w.weight FROM index_weights w "
        "LEFT JOIN instruments i ON i.ticker = w.ticker AND i.kind = 'share' "
        "WHERE w.index_id = ? AND w.date = ? ORDER BY w.weight DESC",
        (index_id, day),
    )
    return day, [tuple(r) for r in rows]


def labels(conn: sqlite3.Connection) -> dict[tuple[str, str], dict]:
    """Метки laya: {(kind, key): результат}."""
    rows = conn.execute("SELECT kind, key, result_json FROM laya_labels")
    return {(kind, key): json.loads(result) for kind, key, result in rows}
