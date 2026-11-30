"""Линтер формулировок плашки: только факты, без советов (39-ФЗ)."""

import re

WORDS = re.compile(
    r"\b(купите|купи|покупайте|продайте|продавайте|продай|рекомендуем|рекомендую|советуем|"
    r"советую|лучше|следует|рассмотрите|обратите внимание|добавьте|попробуйте|подумайте|"
    r"выберите|имеет смысл|разумно|можно выбрать|оптимально|правильнее)\b",
    re.IGNORECASE,
)
# «стоит» само по себе — факт («стоит 100 ₽»); совет — только «стоит» + инфинитив.
WORTH = re.compile(r"\bстоит\s+\w+(?:ть|ться|чь)\b", re.IGNORECASE)
# Повелительное наклонение: -ите/-йте в начале предложения или после «не».
IMPERATIVE = re.compile(r"(?:^|[.!?;:]\s*|\bне\s+)(\w+(?:ите|йте))\b", re.IGNORECASE)
NOT_IMPERATIVE = {"кредите", "депозите", "лимите", "сайте", "транзите", "аппетите"}


def problems(text: str) -> list[str]:
    """Слова и фразы-советы, найденные в тексте."""
    found = [m.group(0) for m in WORDS.finditer(text)] + [m.group(0) for m in WORTH.finditer(text)]
    found += [w for w in IMPERATIVE.findall(text) if w.lower() not in NOT_IMPERATIVE]
    return list(dict.fromkeys(found))


def check(resp) -> list[str]:
    """Проверить заголовок и факты вердикта; пустой список — формулировки чистые."""
    found = []
    for text in [resp.headline, *resp.facts]:
        found += [f"«{word}» в: {text}" for word in problems(text)]
    return found
