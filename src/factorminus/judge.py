"""ИИ-судья: laya выбирает вердикт по тексту графа связей, код проверяет его по фактам (decide).
graph_text — одна функция для обучения и для работы: обученные головы читают именно этот текст."""

import importlib.util
import os
import threading
from pathlib import Path
from typing import NamedTuple

from . import config, facts, market, profiles, rules
from .texts import num

PACKAGED = Path(__file__).with_name("heads")  # обученные головы в пакете: laya работает из коробки
MODELS = Path("data/models")  # веса laya из архива fm-data: кэш Hugging Face без сети
QUESTIONS = {
    "verdict": {
        "type": "choice",
        "instructions": "Какой вердикт дать этой покупке для данного портфеля?",
        "criteria": {
            "duplicate": "покупка почти повторяет фонд, который уже есть в портфеле",
            "increases_concentration": "слишком большая доля портфеля приходится на одного эмитента или группу компаний",
            "increases_skew": "растёт перекос портфеля в одну отрасль",
            "positive": "покупка добавляет новую отрасль или снижает перекос",
            "neutral": "значимой связи с портфелем нет",
        },
    }
}
POSITIVE = ("reduces_skew", "adds_factor")  # «positive» у laya; порядок — приоритет правил
WARNINGS = {"duplicate", "increases_concentration", "increases_skew"}
KIND = {"etf": "фонд", "share": "акция"}


class Judgement(NamedTuple):
    verdict: str  # duplicate | increases_concentration | increases_skew | positive | neutral
    probabilities: dict
    route: str  # auto — laya уверена; review — не уверена


class FakeJudge:
    """Для тестов: заданный вердикт и route; запоминает тексты графа."""

    failed = False

    def __init__(self, verdict: str, route: str = "auto"):
        self.verdict, self.route, self.texts = verdict, route, []

    def judge(self, text: str) -> Judgement:
        self.texts.append(text)
        return Judgement(self.verdict, {self.verdict: 1.0}, self.route)


class LayaJudge:
    """laya.Agent(vegaml="0.8b") и обученные головы; загрузка один раз.
    Один замок на загрузку и predict: запросы API приходят из разных потоков."""

    def __init__(self, heads: Path | None = None):
        self.heads, self.agent = Path(heads or heads_dir()), None
        self.last = None  # последний ответ: оценка сравнивает его с итогом системы
        self.lock = threading.Lock()
        self.failed = False  # последний вызов laya упал: /health показывает правила

    def load(self) -> None:
        with self.lock:
            if self.agent is not None:
                return
            if MODELS.is_dir():
                os.environ.setdefault("HF_HUB_CACHE", str(MODELS.resolve()))
                os.environ.setdefault("HF_HUB_OFFLINE", "1")
            import laya

            agent = laya.Agent(vegaml="0.8b")
            agent.load_calibration(str(self.heads))
            self.agent = agent

    def judge(self, text: str) -> Judgement:
        self.load()
        with self.lock:
            self.failed = True
            a = self.agent.predict(text, QUESTIONS)["answers"]["verdict"]
            self.failed = False
            self.last = Judgement(a["choice"], a.get("probabilities", {}), a.get("route", "review"))
            return self.last


def installed() -> bool:
    return importlib.util.find_spec("laya") is not None


def own_heads() -> Path:
    """Свои головы (fm judge train): FM_JUDGE_HEADS или data/judge от текущей папки, как FM_DB."""
    return Path(config.get("FM_JUDGE_HEADS", "data/judge"))


def heads_dir() -> Path:
    """Головы для работы: свои, если обучены или заданы явно, иначе головы из пакета."""
    own = own_heads()
    return own if (own / "manifest.json").exists() or config.get("FM_JUDGE_HEADS") else PACKAGED


def available(heads: Path | None = None) -> bool:
    """laya установлена и головы есть."""
    return installed() and (Path(heads or heads_dir()) / "manifest.json").exists()


def p(x: float) -> str:
    return f"{x:.1f}%".replace(".", ",")


def main_factor(u, iid: str) -> str:
    prof = u.profiles[iid][0]
    return max(prof, key=prof.get)


def inside(u, fund: str, iid: str) -> float | None:
    """Вес бумаги внутри фонда по его составу (индекс или раскрытие УК)."""
    row = u.info[fund]
    if row["kind"] != "etf":
        return None
    return u.members.get(profiles.comp_key(row), (None, {}))[1].get(iid)


def shared(u, a: str, b: str) -> tuple[float, list] | None:
    """Пересечение составов двух фондов: сумма min(весов) и общие бумаги по убыванию.
    None — состав известен не у обоих."""
    wa, wb = (u.members.get(profiles.comp_key(u.info[x]), (None, {}))[1] for x in (a, b))
    if not wa or not wb:
        return None
    both = {k: min(wa[k], wb[k]) for k in wa.keys() & wb.keys() if k != profiles.INDEX_REST}
    return sum(both.values()), sorted(both, key=lambda k: -both[k])


def groups_of(u, issuer: str | None, kind: str) -> set:
    key = (issuer or "").casefold()
    return {
        g["group_name"]
        for g in u.groups
        if key and g["issuer"].casefold() == key and g["type"] == kind
    }


def links(c, pid: str) -> list[str]:
    """Связи покупки с одной позицией портфеля."""
    u, m, buy = c["u"], c["m"], c["buy"]
    rb, rp = u.info[buy], u.info[pid]
    ib, ip = facts.issuer_of(rb), facts.issuer_of(rp)
    bits = []
    if ib and ip and ib.casefold() == ip.casefold():
        bits.append(f"тот же эмитент {ib}")
    if rb["role"] == rp["role"] == "index_fund" and rb["index_id"] == rp["index_id"]:
        bits.append(f"оба фонда повторяют индекс {rb['index_id']}")
    if w := inside(u, pid, buy):
        bits.append(f"внутри фонда {rp['ticker']} покупаемая бумага весит {p(100 * w)}")
    if w := inside(u, buy, pid):
        bits.append(f"внутри покупаемого фонда эта бумага весит {p(100 * w)}")
    own = groups_of(u, ib, "ownership") & groups_of(u, ip, "ownership")
    if own and ib.casefold() != ip.casefold():
        bits.append(f"одна группа компаний: {', '.join(sorted(own))}")
    if groups_of(u, ib, "state_owner") and groups_of(u, ip, "state_owner"):
        bits.append("обе компании с госучастием")
    fb = main_factor(u, buy)
    if fb == main_factor(u, pid) and fb != "other":
        bits.append(f"одна отрасль: {rules.FACTORS[fb]}")
    funds = rb["kind"] == rp["kind"] == "etf"
    if funds and (sh := shared(u, buy, pid)):
        bits.append(f"пересечение составов {p(100 * sh[0])}")
    # фонд к фонду — лучший из фондов на тот же индекс, как в факте о близком фонде
    pr = facts.best_pair(c, pid)[1] if funds else market.pair(m, buy, pid)
    if pr and pr["corr"] is not None and pr["corr"] >= 0.5:
        etf = funds and pr["te"] is not None
        bits.append(
            f"корреляция цен {num(pr['corr'])}" + (f", расхождение {pr['te']:.0%}" if etf else "")
        )
    sh = market.shocks(m, buy, pid, c["w"].worst)
    if sh and sh["corr_worst"] is not None and sh["corr_worst"] >= 0.7:
        bits.append(
            f"в худшие дни рынка падали вместе {sh['both_fell_n']} из {sh['worst_n']}, "
            f"корреляция в шоки {num(sh['corr_worst'])}"
        )
    return bits


def top(d: dict) -> tuple[str, float]:
    k = max(d, key=d.get) if d else None
    return (k, d[k]) if k else ("нет", 0.0)


def graph_text(c: dict) -> str:
    """Текст графа связей для laya: покупка, связи с позициями, итоговые доли после покупки."""
    u, buy, before = c["u"], c["buy"], c["before"]
    total = sum(before.values()) + c["cash"]
    rb, fb = u.info[buy], main_factor(u, buy)
    lines = [
        f"Покупка: {rb['ticker']} ({KIND.get(rb['kind'], 'облигация')}, отрасль "
        f"{rules.FACTORS[fb]}) на {p(100 * c['amount'] / total)} портфеля. "
        f"В портфеле {len(before)} позиций, деньги {p(100 * c['cash'] / total)}.",
        "Связи покупки с позициями портфеля:",
    ]
    for pid, val in sorted(before.items(), key=lambda kv: -kv[1]):
        bits = links(c, pid)
        lines.append(
            f"- {u.info[pid]['ticker']} ({p(100 * val / total)} портфеля): "
            + ("; ".join(bits) if bits else "связей нет")
        )
    lines.append(totals(c, facts.issuer_of(rb) or ""))
    return "\n".join(lines)


def totals(c: dict, own: str) -> str:
    """Итоговые доли до и после покупки: отрасль, эмитент, эмитент покупки, группа."""
    eb, ea = c["eb"], c["ea"]
    (kb, vb), (ka, va) = top(facts.risk(eb)), top(facts.risk(ea))
    (ib, vib), (ia, via) = top(eb["issuers"]), top(ea["issuers"])
    sb, sa = (facts.share_of(e["issuers"], own) if own else 0 for e in (eb, ea))
    gb, ga = (max(e["groups"].values(), default=0.0) for e in (eb, ea))
    fb, fa = (rules.FACTORS.get(k, k) for k in (kb, ka))
    return (
        f"Итог после покупки: крупнейшая отрасль {fa} {p(va)} (было {fb} {p(vb)}); "
        f"крупнейший эмитент {ia} {p(via)} (было {ib} {p(vib)}); "
        f"доля эмитента покупки {p(sa)} (было {p(sb)}); "
        f"крупнейшая группа компаний {p(ga)} (было {p(gb)})."
    )


def decide(rules_verdict: str, fired: set, gray: set, j: Judgement | None) -> tuple[str, str]:
    """(вердикт, echelon): laya решает, код проверяет (схема 1а ТЗ 2.6).

    Ответ laya принимается при любом route, если не противоречит фактам кода: у предупреждения
    есть свой факт, positive и neutral — без сработавших предупреждений (их laya не понижает).
    Пограничный факт серой зоны (gray) подтверждает своё предупреждение, только если laya уверена.
    """
    if j is None:
        return rules_verdict, "rules"
    v = j.verdict
    if v in WARNINGS:
        if v in fired:
            return v, "laya"
        if v in gray:
            return (v, "laya") if j.route == "auto" else (rules_verdict, "laya_review")
        return rules_verdict, "laya_unsupported"
    if fired & WARNINGS:
        return rules_verdict, "laya_unsupported"
    if v == "neutral":
        return "neutral", "laya"
    supported = [x for x in POSITIVE if x in fired]
    return (supported[0], "laya") if supported else (rules_verdict, "laya_unsupported")
