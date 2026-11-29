import pytest
from test_engine import ask, synth_conn

from factorminus import judge, synth
from factorminus.engine import Engine

OIL = {f"SYN_OIL{i}": 120_000 for i in range(1, 5)}


def engine_with(verdict, route="auto"):
    return Engine(synth_conn(), mcp=synth.OfflineMcp(), judge=judge.FakeJudge(verdict, route))


@pytest.mark.parametrize(
    "said, route, want, echelon",
    [
        ("duplicate", "auto", "duplicate", "laya"),  # уверена, есть подтверждающий факт
        ("neutral", "review", "duplicate", "laya_review"),  # не уверена — решают правила
        ("increases_skew", "auto", "duplicate", "laya_unsupported"),  # факта нет — правила
        ("neutral", "auto", "duplicate", "laya_unsupported"),  # предупреждение не понижается
        ("positive", "auto", "duplicate", "laya_unsupported"),
    ],
)
def test_judge_control_on_duplicate_case(said, route, want, echelon):
    resp = ask(engine_with(said, route), {"SYN_IDXA": 900_000}, "SYN_IDXB", cash=100_000)
    assert (resp.verdict, resp.trace.echelon, resp.trace.laya_used) == (want, echelon, True)


@pytest.mark.parametrize(
    "portfolio, buy, want",
    [
        (
            {**OIL, "SYN_SBER": 300_000},
            "SYN_GOLD",
            "reduces_skew",
        ),  # сработали оба: снижение перекоса
        (
            {"SYN_OIL1": 200_000, "SYN_SBER": 200_000, "SYN_MET": 200_000},
            "SYN_MONEY",
            "adds_factor",
        ),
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


@pytest.mark.ml
def test_trained_judge_on_hand_and_demo():
    """Настоящая laya с головами из data/judge: вся система — 10 из 10 демо, laya одна — ≥ 85%."""
    import json
    from pathlib import Path

    from conftest import REAL_DB

    from factorminus import judge_train

    heads = REAL_DB.parent / "judge"
    if not judge.available(heads):
        pytest.skip("нет голов: fm judge train")
    rows = [
        r for r in json.loads((heads / "control.json").read_text()) if r["set"] in ("hand", "demo")
    ]
    engines, spy = judge_train.engines(Path(REAL_DB)), judge_train.Spy(judge.LayaJudge(heads))
    for r in rows:
        e = engines["real" if r.get("src") == "real" else "synth"]
        e.judge = spy
        resp = e.verdict(judge_train.request(r["pos"], r["cash"], r["buy"], r["amount"]))
        r.update(laya=spy.last.verdict, system=judge_train.cls(resp.verdict))
    demo, hand = ([r for r in rows if r["set"] == s] for s in ("demo", "hand"))
    assert [r["id"] for r in demo if r["system"] not in r["want"]] == []
    assert sum(r["laya"] in r["want"] for r in hand) / len(hand) >= 0.85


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
