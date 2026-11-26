"""Разметка описаний: laya (если установлена) и детерминированный FakeLabeler для тестов."""

import hashlib
import importlib.util
import itertools
import json
from datetime import UTC, datetime

from . import profiles, rules

DUPLICATE = {
    "type": "score",
    "instructions": "Насколько покупаемая бумага дублирует по факторам позицию в портфеле инвестора?",
    "criteria": ["разные активы", "частичное пересечение", "практически один и тот же актив"],
}
FACTOR_HINTS = {
    "oil_gas": "нефть и газ: добыча, переработка, транспорт нефти и газа",
    "finance": "банки, страхование, биржа, финансовые услуги",
    "materials": "металлы, горная добыча, удобрения, лес и сырьё",
    "tech": "технологии: интернет, софт, IT-сервисы",
    "consumer": "розничная торговля, продукты, потребительские товары",
    "telecom": "связь и телеком-операторы",
    "utilities": "электроэнергетика и сети",
    "real_estate": "девелопмент и недвижимость",
    "industrials": "промышленность, транспорт, авиация, логистика",
    "health_care": "медицина и фармацевтика",
    "gold": "золото и драгоценные металлы",
    "rate": "облигации, доход зависит от процентной ставки",
    "cash_like": "денежный рынок, РЕПО, деньги",
    "other": "смешанный набор разных активов или неясно",
}
MIN_PROBABILITY = 0.15  # меньшие вероятности laya — шум, в профиль не идут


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


class LayaLabeler:
    """laya импортируется лениво; Router() без preload: с preload=True — OOM в Docker на 4 ГБ."""

    model = "laya"

    def __init__(self):
        self._router = None

    def predict(self, state: dict, question: dict) -> dict:
        if self._router is None:
            from laya import Router

            self._router = Router()
        res = self._router.predict(state, {"q": question})
        self.model = res.get("routing", {}).get("model", "laya")
        return res["answers"]["q"]

    def duplicate_score(self, a: str, b: str) -> float:
        return float(self.predict({"portfolio_holding": a, "buying": b}, DUPLICATE)["score"]) / 2

    def factor_profile(self, text: str):
        question = {"type": "choice", "criteria": FACTOR_HINTS,
                    "instructions": "К какому фактору риска относится бумага?"}  # fmt: skip
        probs = self.predict({"instrument": text}, question).get("probabilities") or {}
        if isinstance(probs, list):
            probs = dict(zip(FACTOR_HINTS, probs))
        kept = {k: float(p) for k, p in probs.items() if float(p) >= MIN_PROBABILITY}
        if not kept:
            return None
        total = sum(kept.values())
        return {k: p / total for k, p in kept.items()}, max(kept.values())


def laya_installed() -> bool:
    return importlib.util.find_spec("laya") is not None


def label_all(conn, labeler) -> dict:
    """Разметить профили (правило 5) и пары «фонд × фонд»; только изменившиеся тексты."""
    stored = {
        (k, key): h for k, key, h in conn.execute("SELECT kind, key, text_hash FROM laya_labels")
    }
    counts = {"factor": 0, "duplicate": 0}
    for synth in (True, False):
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
