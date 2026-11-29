"""Разметка описаний: кэш меток в laya_labels и детерминированный FakeLabeler для синтетики и тестов.

Онлайн-разметка через laya (LayaLabeler, fm label) удалена в 0.4.0: по README метки описаний
ухудшали точность, а в памяти появлялась вторая модель. Кэш в таблице читается как раньше."""

import hashlib
import itertools
import json
from datetime import UTC, datetime

from . import profiles, rules


class FakeLabeler:
    """По ключевым словам. Детерминированный: для тестов, синтетики и демо без laya."""

    model = "fake"
    KEYWORDS = {"нефт": "oil_gas", "банк": "finance", "золот": "gold", "металл": "materials",
                "облигац": "rate", "денежн": "cash_like", "интернет": "tech"}  # fmt: skip

    def duplicate_score(self, a: str, b: str) -> float | None:
        a, b = a.lower(), b.lower()
        if "активн" in a or "активн" in b:
            return 0.1
        return 0.95 if "индекс" in a and "индекс" in b else None

    def factor_profile(self, text: str):
        found = sorted({f for k, f in self.KEYWORDS.items() if k in text.lower()})
        return ({f: 1 / len(found) for f in found}, 0.9) if found else None


def label_all(conn, labeler, synth: bool) -> dict:
    """Разметить профили (правило 5) и пары «фонд × фонд» одного набора: синтетики или реальных
    бумаг. Размечаются только изменившиеся тексты."""
    stored = {
        (k, key): h for k, key, h in conn.execute("SELECT kind, key, text_hash FROM laya_labels")
    }
    counts = {"factor": 0, "duplicate": 0}
    u = profiles.load(conn, synth)
    jobs = [("factor", i, [profiles.text(u.info[i])]) for i in profiles.label_targets(u)]
    funds = sorted(i for i, r in u.info.items() if r["kind"] == "etf")
    for a, b in itertools.combinations(funds, 2):
        jobs.append(("duplicate", f"{a}|{b}", [profiles.text(u.info[x]) for x in (a, b)]))
    for kind, key, texts in jobs:
        digest = hashlib.sha256("\0".join(texts).encode()).hexdigest()[:16]
        if stored.get((kind, key)) == digest:
            continue
        result = ask(labeler, kind, texts)
        conn.execute(
            "INSERT OR REPLACE INTO laya_labels VALUES (?, ?, ?, ?, ?, ?)",
            (kind, key, digest, json.dumps(result, ensure_ascii=False), labeler.model,
             datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")),
        )  # fmt: skip
        counts[kind] += 1
    conn.commit()
    return counts


def ask(labeler, kind: str, texts: list[str]) -> dict:
    if kind == "duplicate":
        return {"score": labeler.duplicate_score(*texts)}
    found = labeler.factor_profile(texts[0])
    return {"profile": found[0], "confidence": found[1]} if found else {"profile": None}


def unsure(score: float | None) -> bool:
    lo, hi = rules.UNSURE
    return score is not None and lo <= score <= hi
