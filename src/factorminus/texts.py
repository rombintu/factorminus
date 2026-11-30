"""Тексты плашки: только шаблоны с подстановкой чисел из расчёта, числа по-русски."""

from . import rules

T = {
    "same_index": "{buy} повторяет тот же индекс, что ваш {fund}",
    "hidden_duplicate": "Фонд {buy} почти повторяет {fund}: корреляция {corr}, расхождение {te}",
    "close_fund": "Фонд {buy} близок к {fund}: корреляция {corr}, расхождение {te}",
    "same_instrument": "Доля эмитента {issuer} станет {after}",
    "same_issuer": "В портфеле уже есть {other} — это тот же эмитент",
    "lookthrough": "{issuer}: {direct} напрямую и {via} через {funds}; станет {after}",
    "group": "{after} портфеля — компании группы {group}",
    "skew_up": "{factor}: {before} → {after} вложенных средств",
    "unsure_duplicate": "ИИ: похоже на дубль, но не уверен",
    "skew_down": "{factor}: {before} → {after} вложенных средств",
    "new_factor": "В портфеле появляется фактор «{factor}»",
    "shock_cofall": "В худшие дни рынка {buy} и {other} падали вместе в {both} из {worst} случаев",
    "episode": "{name}: {a} и {b}",
    "diversification": "Эквивалент независимых бумаг {parts}",
    "rate_cluster": "{share} портфеля зависит от ставки",
    "state_share": "{share} портфеля — компании с госучастием",
    "neutral": "Значимого пересечения с портфелем не обнаружено",
    "empty": "Портфель пуст — сравнивать не с чем",
    "sell": "Аудит продажи в MVP не поддерживается",
    "unavailable": "Данные по бумаге сейчас недоступны",
}


def render(key: str, **values) -> str:
    return T[key].format(**values)


def num(x: float, digits: int = 2) -> str:
    """0,92; 1 250 000; минус — типографский."""
    text = f"{abs(x):,.{digits}f}".replace(",", " ").replace(".", ",")
    return ("−" if x < 0 and text.strip("0, ") else "") + text


def pct(x: float, digits: int = 1) -> str:
    """21,5%, 48%, −52%: доли до 0,1 п.п., лишний ноль после запятой не пишется."""
    text = num(x, digits)
    return (text[:-2] if text.endswith(",0") else text) + "%"


def rub(x: float) -> str:
    return num(round(x), 0) + " ₽"


def factor(f: str, capital: bool = False) -> str:
    name = rules.FACTORS.get(f, f)
    return name[:1].upper() + name[1:] if capital else name


def change(before: float | None, after: float | None, fmt=pct) -> str:
    show = lambda x: "—" if x is None else fmt(x)  # noqa: E731
    return f"{show(before)} → {show(after)}"


def render_details(resp, short_history: list[str] = ()) -> list[str]:
    """Доли до и после, эмитенты, пересечения, диверсификация — для раскрытия плашки."""
    lines = ["Факторы:"]
    keys = sorted({*resp.factors_before, *resp.factors_after},
                  key=lambda k: -resp.factors_after.get(k, 0))  # fmt: skip
    for k in keys:
        lines.append(
            f"  {factor(k)}: {change(resp.factors_before.get(k, 0), resp.factors_after.get(k, 0))}"
        )
    top = sorted(resp.issuers_after.items(), key=lambda kv: -kv[1])[:5]
    if top:
        lines.append("Эмитенты (сквозь фонды):")
        lines += [f"  {k}: {change(resp.issuers_before.get(k, 0), v)}" for k, v in top]
    for o in resp.overlaps:
        corr = f", корреляция {num(o.correlation)}" if o.correlation is not None else ""
        lines.append(f"Пересечение {o.kind}: {o.instrument_id}{corr}")
    if resp.diversification:
        b, a = resp.diversification["before"], resp.diversification["after"]
        lines.append("Диверсификация (эквивалент независимых частей):")
        for key, name in (
            ("factors", "по факторам"),
            ("issuers", "по эмитентам"),
            ("prices", "по ценам"),
        ):
            fmt = lambda x: num(x, 1)  # noqa: E731
            lines.append(f"  {name}: {change(getattr(b, key), getattr(a, key), fmt)}")
    if short_history:
        lines.append(
            "Не вошли в расчёт по ценам (меньше 120 будней истории): " + ", ".join(short_history)
        )
    if resp.correlation_to_portfolio is not None:
        lines.append(f"Корреляция с портфелем: {num(resp.correlation_to_portfolio)}")
    return lines
