import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from factorminus import facts, rules, texts, wording
from factorminus.contract import VerdictRequest, VerdictResponse

EXAMPLES = sorted((Path(__file__).parents[1] / "docs/contract/examples").glob("*.json"))
REQUEST = {
    "portfolio": {"positions": [{"instrument_id": "TMOS_TQBR", "value_rub": 270000}], "cash_rub": 30000},
    "operation": "buy",
    "instrument_id": "SBMX_TQBR",
    "amount_rub": 50000,
}  # fmt: skip


def test_five_examples_valid_and_factual():
    names = {p.stem for p in EXAMPLES}
    assert names == {"duplicate", "increases_skew", "reduces_skew", "neutral", "unavailable"}
    for path in EXAMPLES:
        resp = VerdictResponse.model_validate_json(path.read_text())
        assert resp.verdict.value == path.stem
        assert wording.check(resp) == [], path.name
        assert set(resp.factors_after) <= set(rules.FACTORS), path.name
        assert set(resp.trace.rules_fired) <= {r.__name__ for r in facts.RULES} | {"close_fund"}


def test_request_ok_and_synthetic_ids_allowed():
    VerdictRequest.model_validate(REQUEST)
    VerdictRequest.model_validate({**REQUEST, "instrument_id": "SYN_OIL1"})


@pytest.mark.parametrize(
    "patch",
    [
        {"amount_rub": 0},
        {"instrument_id": "sber tqbr"},
        {"operation": "short"},
        {"portfolio": {"positions": [{"instrument_id": "TMOS_TQBR", "value_rub": -1}]}},
    ],
)
def test_bad_request_rejected(patch):
    with pytest.raises(ValidationError):
        VerdictRequest.model_validate({**REQUEST, **patch})


@pytest.mark.parametrize(
    "patch",
    [
        {"verdict": "buy_more"},
        {"severity": "critical"},
        {"flags": ["unknown_flag"]},
        {"factors_after": {"oil": 120.0}},
        {"factors_before": {"oil": 40.0, "banks": 20.0}},  # сумма не около 100
    ],
)
def test_bad_response_rejected(patch):
    data = json.loads(EXAMPLES[0].read_text())
    with pytest.raises(ValidationError):
        VerdictResponse.model_validate({**data, **patch})


@pytest.mark.parametrize(
    "text",
    [
        "Рекомендуем продать TMOS",
        "Лучше купите SBMX",
        "Вам стоит сократить долю",
        "Советуем подождать",
    ],
)
def test_wording_catches_advice(text):
    assert wording.problems(text)


def test_wording_allows_facts():
    assert wording.problems("SBMX повторяет тот же индекс, что ваш TMOS: корреляция 0,92") == []
    assert wording.problems("Стоимость позиции выросла до 50 000 ₽") == []


@pytest.mark.parametrize("word", ["купите", "купи", "покупайте", "продайте", "продавайте", "продай",
                                  "рекомендуем", "рекомендую", "советуем", "советую", "лучше",
                                  "следует"])  # fmt: skip
def test_each_advice_word_caught_alone(word):
    assert [w.lower() for w in wording.problems(f"Вам {word} SBMX сейчас")] == [word]


ADVICE = [
    "Рассмотрите покупку SBMX", "Обратите внимание на долю нефти", "Добавьте облигации",
    "Попробуйте другой фонд", "Подумайте о золоте", "Выберите фонд с меньшей долей нефти",
    "Имеет смысл сократить долю", "Разумно оставить деньги", "Можно выбрать другой фонд",
    "Оптимально держать 10% в золоте", "Правильнее купить облигации", "Стоит купить TGLD",
    "Не покупайте SBMX", "Сократите долю Сбера", "Вам стоит рассмотреть ОФЗ",
]  # fmt: skip
FACTS = [
    "SBMX повторяет тот же индекс, что ваш TMOS", "Корреляция 0,92", "Позиция стоит 100 ₽",
    "Нефть и газ: 41% → 46% портфеля", "В портфеле появляется фактор «золото»",
    "Доля эмитента Сбербанк станет 25,3%", "В портфеле уже есть SBERP — это тот же эмитент",
    "Сбербанк: 15% напрямую и 6,5% через TMOS; станет 25,3%", "Бумага стоит 250 ₽ за лот",
    "39% портфеля — компании группы АФК Система", "Данные по бумаге сейчас недоступны",
    "Значимого пересечения с портфелем не обнаружено", "Портфель пуст — сравнивать не с чем",
    "В худшие дни рынка SBER и VTBR падали вместе в 52 из 61 случаев",
    "Фонд AKME близок к вашему TMOS: корреляция 0,96, расхождение 27%",
    "Эквивалент независимых бумаг по ценам: 1,5 → 1,8", "46% портфеля зависит от ставки",
    "Аудит продажи в MVP не поддерживается", "Компании платят дивиденды", "Индекс вырос на 3%",
]  # fmt: skip


@pytest.mark.parametrize("text", ADVICE)
def test_advice_is_caught(text):
    assert wording.problems(text), text


@pytest.mark.parametrize("text", FACTS)
def test_facts_pass(text):
    assert wording.problems(text) == [], text


def test_templates_have_no_advice():
    sample = {"buy": "SBMX", "fund": "TMOS", "corr": "0,92", "te": "13%", "issuer": "Сбербанк",
              "after": "25,3%", "before": "20%", "other": "SBERP", "direct": "15%", "via": "6,5%",
              "funds": "TMOS", "group": "АФК Система", "factor": "нефть и газ", "both": 52,
              "worst": 61, "name": "в феврале 2022", "a": "−52%", "b": "−53%",
              "parts": "по ценам: 1,5 → 1,8", "share": "41%"}  # fmt: skip
    for key in texts.T:
        assert wording.problems(texts.render(key, **sample)) == [], key
