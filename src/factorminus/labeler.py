"""Метки описаний бумаг в таблице laya_labels: детерминированная разметка по ключевым словам.

Нужна синтетике: по меткам отличаются дубли фондов от близких фондов и профиль без бренда."""

import hashlib
import itertools
import json
from datetime import UTC, datetime

from . import profiles, rules, synth

MODEL = "fake"
KEYWORDS = {
    "нефт": "oil_gas",
    "банк": "finance",
    "золот": "gold",
    "металл": "materials",
    "облигац": "rate",
    "денежн": "cash_like",
    "интернет": "tech",
}


def duplicate_score(a: str, b: str) -> float | None:
    """Близость описаний двух фондов: оба индексные — 0,95, хотя бы один активный — 0,1."""
    a, b = a.lower(), b.lower()
    if "активн" in a or "активн" in b:
        return 0.1
    return 0.95 if "индекс" in a and "индекс" in b else None


def factor_profile(text: str) -> dict:
    found = sorted({f for k, f in KEYWORDS.items() if k in text.lower()})
    if not found:
        return {"profile": None}
    return {"profile": {f: 1 / len(found) for f in found}, "confidence": 0.9}


def jobs(conn, synth_flag: bool) -> list[tuple]:
    """(вид, ключ, тексты): профили бумаг без источника получше и пары «фонд × фонд»."""
    u = profiles.load(conn, synth_flag)
    out = [("factor", i, [profiles.text(u.info[i])]) for i in profiles.label_targets(u)]
    funds = sorted(i for i, r in u.info.items() if r["kind"] == "etf")
    for a, b in itertools.combinations(funds, 2):
        out.append(("duplicate", f"{a}|{b}", [profiles.text(u.info[x]) for x in (a, b)]))
    return out


def label_all(conn, synth_flag: bool) -> dict:
    """Разметить один набор (синтетику или реальные бумаги). Только изменившиеся тексты."""
    sql = "SELECT kind, key, text_hash FROM laya_labels"
    stored = {(k, key): h for k, key, h in conn.execute(sql)}
    counts = {"factor": 0, "duplicate": 0}
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for kind, key, texts in jobs(conn, synth_flag):
        digest = hashlib.sha256("\0".join(texts).encode()).hexdigest()[:16]
        if stored.get((kind, key)) == digest:
            continue
        if kind == "duplicate":
            result = {"score": duplicate_score(*texts)}
        else:
            result = factor_profile(texts[0])
        row = (kind, key, digest, json.dumps(result, ensure_ascii=False), MODEL, stamp)
        conn.execute("INSERT OR REPLACE INTO laya_labels VALUES (?, ?, ?, ?, ?, ?)", row)
        counts[kind] += 1
    conn.commit()
    return counts


def write_synth(conn) -> dict:
    """Синтетика и её разметка: демо и проверки без laya и сети."""
    counts = synth.write(conn)
    label_all(conn, synth_flag=True)
    return counts


def unsure(score: float | None) -> bool:
    lo, hi = rules.UNSURE
    return score is not None and lo <= score <= hi
