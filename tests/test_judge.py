import pytest
from test_engine import ask, synth_conn

from factorminus import judge, synth
from factorminus.engine import PRIORITY, Engine

OIL = {f"SYN_OIL{i}": 120_000 for i in range(1, 5)}


def engine_with(verdict, route="auto"):
    return Engine(synth_conn(), mcp=synth.OfflineMcp(), judge=judge.FakeJudge(verdict, route))


@pytest.mark.parametrize(
    "said, route, want, echelon",
    [
        ("duplicate", "auto", "duplicate", "laya"),  # есть подтверждающий факт
        ("duplicate", "review", "duplicate", "laya"),  # уверенность вне серой зоны не условие
        ("increases_skew", "auto", "duplicate", "laya_unsupported"),  # факта нет — правила
        ("neutral", "review", "duplicate", "laya_unsupported"),  # предупреждение не понижается
        ("positive", "auto", "duplicate", "laya_unsupported"),
    ],
)
def test_judge_control_on_duplicate_case(said, route, want, echelon):
    resp = ask(engine_with(said, route), {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert (resp.verdict, resp.trace.echelon, resp.trace.laya_used) == (want, echelon, True)
    assert resp.trace.route == route


J = judge.Judgement
CONC = "increases_concentration"


@pytest.mark.parametrize(
    "said, fired, gray, want",
    [
        ("increases_skew", {"increases_skew", "duplicate"}, set(), ("increases_skew", "laya")),
        ("increases_skew", {"duplicate"}, set(), ("duplicate", "laya_unsupported")),
        ("positive", {"reduces_skew", "adds_factor"}, set(), ("reduces_skew", "laya")),
        ("positive", {"adds_factor"}, set(), ("adds_factor", "laya")),
        ("positive", set(), set(), ("neutral", "laya_unsupported")),
        ("positive", {"adds_factor", "duplicate"}, set(), ("duplicate", "laya_unsupported")),
        ("neutral", {"adds_factor"}, set(), ("neutral", "laya")),
        ("neutral", {CONC}, set(), (CONC, "laya_unsupported")),
        ("duplicate", set(), {"duplicate"}, ("duplicate", "laya")),  # G1, уверена
        ("duplicate", set(), {"increases_skew"}, ("neutral", "laya_unsupported")),  # чужая зона
        ("neutral", set(), {"duplicate"}, ("neutral", "laya")),
    ],
)
def test_decide_table(said, fired, gray, want):
    """Строки таблицы 1а; route review не меняет итог вне серой зоны."""
    first = next((v for v in PRIORITY if v in fired), "neutral")
    for route in ("auto", "review") if not gray else ("auto",):
        assert judge.decide(first, fired, gray, J(said, {}, route)) == want


def test_decide_gray_unsure_and_without_judge():
    unsure = J("duplicate", {}, "review")
    assert judge.decide("neutral", set(), {"duplicate"}, unsure) == ("neutral", "laya_review")
    assert judge.decide("neutral", set(), {"duplicate"}, None) == ("neutral", "rules")


C03 = ({f"SYN_OIL{i}": 120_000 for i in range(1, 5)} | {"SYN_SBER": 300_000}, "SYN_OIL5", 220_000)
# демо «Перекос в нефть» после двух шагов: нефть 350 / 700 = 50% вложенных
SKEW50 = {
    "SYN_OIL1": 100_000,
    "SYN_OIL2": 100_000,
    "SYN_OIL3": 100_000,
    "SYN_SBER": 200_000,
    "SYN_MET": 100_000,
    "SYN_OIL5": 50_000,
    "SYN_GOLD": 50_000,
}
SKEW76 = {f"SYN_OIL{i}": 100_000 for i in range(1, 5)} | {"SYN_SBER": 125_000}  # нефть 76,2%


@pytest.mark.parametrize(
    "pos, buy, cash, amount, fired",
    [
        (C03[0], C03[1], C03[2], 50_000, True),  # 61,5% → 63,9%: ≥ 50% и рост 2,4 п.п.
        (SKEW50, "SYN_OIL4", 300_000, 35_000, True),  # 50% → 52,4%: рост ≥ 2 п.п.
        (SKEW50, "SYN_OIL4", 300_000, 25_000, False),  # 50% → 51,7%: шум (L31)
        (SKEW76, "SYN_OIL5", 100_000, 25_000, True),  # 76,2% → 77,3%: ≥ 75% и рост ≥ 1 п.п.
        (SKEW76, "SYN_OIL5", 100_000, 20_000, False),  # 76,2% → 77,1%: рост < 1 п.п.
    ],
)
def test_skew_up_thresholds_from_manual_labels(pos, buy, cash, amount, fired):
    """G2 больше не серая зона: пороги R7 из ручной разметки 30.11, решают правила."""
    resp = ask(Engine(synth_conn()), pos, buy, cash=cash, amount=amount)
    assert ("skew_up" in resp.trace.rules_fired) == fired


def test_gray_g1_close_fund_raised_only_by_sure_judge():
    pos, buy = {"SYN_IDXA": 900_000}, "SYN_DIVF"
    sure = ask(engine_with("duplicate"), pos, buy, cash=100_000)
    unsure = ask(engine_with("duplicate", "review"), pos, buy, cash=100_000)
    assert (sure.verdict, sure.trace.echelon) == ("duplicate", "laya")
    assert sure.headline.startswith("Фонд SYN_DIVF близок к")
    assert (unsure.verdict, unsure.severity, unsure.trace.echelon) == (
        "neutral",
        "info",
        "laya_review",
    )
    assert unsure.headline.startswith("Фонд SYN_DIVF близок к")
    assert unsure.facts[0] == "ИИ: похоже на дубль, но не уверен"
    assert "ИИ:" not in " ".join(sure.facts)
    calm = ask(engine_with("neutral", "review"), pos, buy, cash=100_000)
    assert (calm.trace.echelon, calm.verdict) == ("laya", "neutral")
    assert not any(f.startswith("ИИ:") for f in calm.facts)


THREE = {"SYN_OIL1": 200_000, "SYN_SBER": 200_000, "SYN_MET": 200_000}


@pytest.mark.parametrize(
    "portfolio, buy, want",
    [
        ({**OIL, "SYN_SBER": 300_000}, "SYN_GOLD", "reduces_skew"),
        (THREE, "SYN_MONEY", "adds_factor"),
    ],
)
def test_positive_maps_to_fired_rule(portfolio, buy, want):
    resp = ask(engine_with("positive"), portfolio, buy, cash=300_000)
    assert (resp.verdict, resp.trace.echelon) == (want, "laya")


def test_without_judge_rules_decide():
    resp = ask(Engine(synth_conn()), {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert (resp.trace.echelon, resp.trace.laya_used) == ("rules", False)


def test_plaque_text_comes_from_facts_not_from_judge():
    resp = ask(engine_with("duplicate"), {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert resp.headline == "SYN_IDXB повторяет тот же индекс, что ваш SYN_IDXA"


def text(portfolio, buy, cash=100_000):
    fake = judge.FakeJudge("neutral")
    ask(Engine(synth_conn(), judge=fake), portfolio, buy, cash=cash)
    return fake.texts[-1]


def test_graph_text_links():
    t = text({"SYN_IDXA": 800_000, "SYN_SBERP": 100_000}, "SYN_SBER")
    assert t.startswith("Покупка: SYN_SBER (акция, отрасль банки и финансы)")
    assert "- SYN_SBERP (10,0% портфеля): тот же эмитент ПАО Синтбанк" in t
    assert "внутри фонда SYN_IDXA покупаемая бумага весит 15,0%" in t
    assert "Итог после покупки:" in t
    assert "оба фонда повторяют индекс SYNIDX" in text({"SYN_IDXA": 900_000}, "SYN_IDXB")
    assert "внутри покупаемого фонда эта бумага весит 15,0%" in text(
        {"SYN_SBER": 900_000}, "SYN_IDXA"
    )


def test_graph_text_fund_pairs():
    """Пара фондов: пересечение составов и цифры корреляции через запятую, как на плашке."""
    t = text({"SYN_IDXA": 900_000}, "SYN_IDXB")
    assert "пересечение составов 100,0%; корреляция цен 1,00" in t
    assert "корреляция цен 0,95, расхождение 3" in text({"SYN_IDXA": 900_000}, "SYN_DIVF")


@pytest.mark.ml
def test_trained_judge_on_hand_and_demo():
    """Настоящая laya с головами из пакета: вся система — демо без ошибок, laya одна — ≥ 85%."""
    from conftest import REAL_DB

    from factorminus import judge_train

    heads = judge.PACKAGED
    if not judge.available(heads):
        pytest.skip("laya не установлена: uv sync --extra ml")
    engines, laya = judge_train.engines(REAL_DB), judge.LayaJudge(heads)
    hand = [judge_train.judged(engines, laya, r) for r in judge_train.hand_rows(engines)[0]]
    demo = [judge_train.judged(engines, laya, r) for r in judge_train.demo_rows(engines)[0]]
    assert [r["id"] for r in demo if r["system"] not in r["want"]] == []
    assert sum(r["laya"] in r["want"] for r in hand) / len(hand) >= 0.85


def test_labelled_keeps_rules_verdict():
    """Самописец обучения не меняет вердикт правил ни при каком наборе фактов."""
    from factorminus import judge_train

    e = Engine(synth_conn(), mcp=synth.OfflineMcp())
    cases = [({"SYN_IDXA": 900_000}, "SYN_IDXB"), (dict(C03[0]), "SYN_OIL5")]
    cases += [({"SYN_OIL1": 200_000, "SYN_SBER": 200_000}, "SYN_MONEY")]
    for pos, buy in cases:
        row = judge_train.labelled(e, {"pos": pos, "cash": 220_000, "buy": buy, "amount": 50_000})
        e.judge = None
        assert row["cls"] == judge_train.cls(ask(e, pos, buy, cash=220_000).verdict)
        assert row["zone"] is None
    close = {"pos": {"SYN_IDXA": 900_000}, "cash": 100_000, "buy": "SYN_DIVF", "amount": 50_000}
    assert judge_train.labelled(e, close)["zone"] == "G1"


def test_split_pool_natural_calibration_and_neutral_share():
    from factorminus import judge_train

    labels = ["neutral"] * 40 + ["duplicate"] * 30 + ["positive"] * 30
    rows = [{"cls": c, "zone": None} for c in labels] + [{"cls": "neutral", "zone": "G1"}]
    fit, cal = judge_train.split_pool(rows, total=20, n_cal=10)
    assert all(r["zone"] is None for r in fit + cal) and cal == rows[:10]
    neutral = sum(r["cls"] == "neutral" for r in fit)
    assert neutral == round(20 * 30 / 90)  # доля нейтральных в остатке


class Broken:
    def judge(self, text):
        raise RuntimeError("головы повреждены")


def test_judge_failure_falls_back_to_rules(capsys):
    resp = ask(
        Engine(synth_conn(), judge=Broken()), {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000
    )
    assert (resp.verdict, resp.trace.echelon) == ("duplicate", "rules")
    assert "ИИ-судья недоступен" in capsys.readouterr().err


def test_judge_not_asked_for_paper_outside_base():
    fake = judge.FakeJudge("duplicate")
    resp = ask(
        Engine(synth_conn(), mcp=synth.OfflineMcp(), judge=fake),
        {"SYN_SBER": 100_000},
        "SYN_GHOST",
        cash=100_000,
    )
    assert "preliminary" in resp.flags and fake.texts == [] and resp.trace.echelon == "rules"


def test_neutral_needs_no_support_when_no_warning_fired():
    """Без факта-предупреждения laya свободно выбирает neutral вместо positive."""
    oil = {"SYN_OIL1": 200_000, "SYN_SBER": 200_000, "SYN_MET": 200_000}
    resp = ask(engine_with("neutral"), oil, "SYN_MONEY", cash=300_000)
    assert (resp.verdict, resp.trace.echelon) == ("neutral", "laya")


def test_warnings_switch_between_each_other_with_support():
    """Между предупреждениями laya выбирает, если у выбранного есть факт (R3 и R5 при C07)."""
    resp = ask(
        engine_with("increases_concentration"),
        {"SYN_IDXA": 600_000, "SYN_SBER": 100_000},
        "SYN_SBER",
        cash=300_000,
    )
    assert (resp.verdict, resp.trace.echelon) == ("increases_concentration", "laya")
