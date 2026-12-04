"""Синтетический рынок для тестов и демо без токена: та же база, id SYN_*, source='synth'.

Доходность бумаги: r = β·рынок + Σγ·фактор + шум. Цены — накопленная доходность от 100.
"""

from datetime import UTC, date, datetime, timedelta

import numpy as np

from .mcp import McpError

SEED = 42
DAYS = 1500
END = date(2026, 11, 20)  # фиксированная дата: одинаковый seed даёт одинаковые данные
SHOCKS = [(60, 30), (560, 20), (1150, 150)]  # (первый торговый день, длина)
VOL = {
    "market": 0.009,
    "oil": 0.011,
    "banks": 0.01,
    "metals": 0.012,
    "tech": 0.014,
    "rate": 0.0012,
    "gold": 0.009,
    "group": 0.01,
}

# бренд: (название, компания, сектор, описание)
BRANDS = {
    "oil1": (
        "Синтнефть",
        "ПАО Синтнефть",
        "energy",
        "Добыча и переработка нефти в Западной Сибири.",
    ),
    "oil2": (
        "Северный баррель",
        "ПАО Северный баррель",
        "energy",
        "Нефтяная компания полного цикла.",
    ),
    "oil3": ("Уралойл", "ПАО Уралойл", "energy", "Добыча нефти и газового конденсата."),
    "oil4": ("Каспий Петро", "ПАО Каспий Петро", "energy", "Морская добыча нефти на шельфе."),
    "oil5": ("Тайга Энерджи", "ПАО Тайга Энерджи", "energy", "Независимый производитель нефти."),
    "sber": ("Синтбанк", "ПАО Синтбанк", "financial", "Крупнейший универсальный банк страны."),
    "vtb": ("Госбанк Синт", "ПАО Госбанк Синт", "financial", "Второй по размеру банк, госучастие."),
    "met": ("Синтметалл", "ПАО Синтметалл", "materials", "Производство никеля и палладия."),
    "tech": ("Синтех", "МКПАО Синтех", "it", "Интернет-сервисы: поиск, такси, доставка."),
    "newt": ("Нейросинт", "ПАО Нейросинт", "it", "Разработчик ИИ-сервисов, недавнее IPO."),
    "hold": ("Синт Холдинг", "ПАО Синт Холдинг", "other", "Диверсифицированный холдинг."),
    "htel": ("Синтсвязь", "ПАО Синтсвязь", "telecom", "Мобильный оператор, дочка Синт Холдинга."),
    "hdev": ("Синтстрой", "ПАО Синтстрой", "real_estate", "Девелопер, дочка Синт Холдинга."),
    "idxa": (
        "Синт Индекс Рынка",
        "УК Альфа-Синт",
        "other",
        "Биржевой фонд повторяет индекс SYNIDX: крупнейшие компании Синт-рынка.",
    ),
    "idxb": (
        "Индекс Синт-биржи",
        "УК Бета-Синт",
        "other",
        "Фонд отслеживает индекс Синт-биржи и вкладывает в его акции.",
    ),
    "capf": (
        "Лидеры капитала",
        "УК Гамма-Синт",
        "other",
        "Фонд вкладывает в акции двенадцати крупнейших компаний страны пропорционально "
        "их капитализации.",
    ),
    "divf": (
        "Дивидендный поток",
        "УК Дельта-Синт",
        "other",
        "Активный фонд дивидендных акций: нефтяные компании и банки.",
    ),
    "gold": ("Синт Золото", "УК Альфа-Синт", "other", "Фонд на физическое золото."),
    "money": ("Синт Ликвидность", "УК Бета-Синт", "other", "Фонд денежного рынка: сделки РЕПО."),
    "ofz": ("Минфин Синт", "Минфин Синт", "government", "Государственные облигации."),
}

# id: (бренд, kind, role, название, вес в SYNIDX, %); все id получают префикс SYN_
PAPERS = {
    "OIL1": ("oil1", "share", "share", "Синтнефть", 14),
    "OIL2": ("oil2", "share", "share", "Северный баррель", 10),
    "OIL3": ("oil3", "share", "share", "Уралойл", 8),
    "OIL4": ("oil4", "share", "share", "Каспий Петро", 5),
    "OIL5": ("oil5", "share", "share", "Тайга Энерджи", 3),
    "SBER": ("sber", "share", "share", "Синтбанк", 15),
    "SBERP": ("sber", "share", "share", "Синтбанк — привилегированные акции", 2),
    "VTB": ("vtb", "share", "share", "Госбанк Синт", 5),
    "MET": ("met", "share", "share", "Синтметалл", 10),
    "TECH": ("tech", "share", "share", "Синтех", 12),
    "NEWT": ("newt", "share", "share", "Нейросинт", 0),
    "HOLD": ("hold", "share", "share", "Синт Холдинг", 8),
    "HTEL": ("htel", "share", "share", "Синтсвязь", 8),
    "HDEV": ("hdev", "share", "share", "Синтстрой", 0),
    "HTELB": ("htel", "bond", "corp_bond", "Синтсвязь БО-01", 0),
    "IDXA": ("idxa", "etf", "index_fund", "Синт Индекс Рынка", 0),
    "IDXB": ("idxb", "etf", "index_fund", "Индекс Синт-биржи", 0),
    "CAPF": ("capf", "etf", "active_fund", "Лидеры капитала", 0),
    "DIVF": ("divf", "etf", "active_fund", "Дивидендный поток", 0),
    "GOLD": ("gold", "etf", "gold_fund", "Синт Золото", 0),
    "MONEY": ("money", "etf", "money_fund", "Синт Ликвидность", 0),
    "OFZ2": ("ofz", "bond", "ofz", "ОФЗ-Синт 2 года", 0),
    "OFZ8": ("ofz", "bond", "ofz", "ОФЗ-Синт 8 лет", 0),
    "MARKET": (None, "index", "market", "Синт-индекс SYNIDX", 0),  # рынок: доходность индекса
}
WEIGHTS = {k: v[4] for k, v in PAPERS.items() if v[4]}  # состав индекса SYNIDX
MATURITY = {"OFZ2": "2028-11-20", "OFZ8": "2034-11-20", "HTELB": "2029-06-01"}
SHORT_HISTORY = 40
# Шум фондов к индексу: ошибка слежения в коридорах EXPECTED["twin_te"] и ["dividend_min_te"].
NOISE = {"IDXB": 0.0031, "CAPF": 0.0034, "DIVF": 0.008}


def trading_days() -> list[str]:
    days, d = [], END
    while len(days) < DAYS:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= timedelta(days=1)
    return days[::-1]


DATES = trading_days()
EXPECTED = {
    "market": "SYN_MARKET",
    "index_twins": ["SYN_IDXA", "SYN_IDXB"],
    "twin_min_corr": 0.95,
    "twin_te": (0.10, 0.15),  # ошибка слежения дублей, как у реальных EQMX/TMOS (0,16–0,18)
    "dividend_min_te": 0.30,  # дивидендный фонд не дубль индекса, как DIVD/TMOS (0,31),
    "dividend_min_corr": 0.95,  # но близок к нему по корреляции, как DIVD/TMOS (0,95)
    "hidden_duplicate": "SYN_CAPF",  # тот же индекс, но без слова «индекс»
    "dividend_fund": "SYN_DIVF",
    "dividend_mix": {"oil": 35, "banks": 35, "market": 30},
    "oil": [f"SYN_OIL{i}" for i in range(1, 6)],
    "oil_corr": (0.6, 0.8),
    "banks": ["SYN_SBER", "SYN_VTB"],
    "same_brand": ["SYN_SBER", "SYN_SBERP"],
    "gold": "SYN_GOLD",
    "gold_max_market_corr": 0.05,
    "money_fund": "SYN_MONEY",
    "money_max_daily_vol": 0.0005,
    "ofz_by_duration": ["SYN_OFZ2", "SYN_OFZ8"],  # дюрация 2 и 8 лет
    "short_history": ("SYN_NEWT", SHORT_HISTORY),
    "shocks": [(DATES[s], DATES[s + n - 1]) for s, n in SHOCKS],
    "shock_pair": ["SYN_SBER", "SYN_VTB"],
    "shock_corr_min": 0.8,
    "normal_resid_corr": (0.3, 0.5),
    "group": {"parent": "SYN_HOLD", "members": ["SYN_HTEL", "SYN_HDEV", "SYN_HTELB"]},
    "missing_id": "SYN_GHOST",  # бумаги нет в базе: флаг preliminary на этапе 2
}


# Бумага, которой нет в базе: её карточку отдаёт OfflineMcp (путь preliminary без сети).
GHOST = {
    "instrument": {"ticker": "SYN_GHOST", "name": "Синт Призрак", "assetUid": "SYN_ASSET_GHOST"},
    "asset": {"name": "Синтетический актив «Синт Призрак»", "brand": {"uid": "SYN_BRAND_GHOST"}},
    "brand": {
        "uid": "SYN_BRAND_GHOST",
        "name": "Синт Призрак",
        "company": "ПАО Синт Призрак",
        "sector": "it",
        "description": "Облачные сервисы, IPO в этом году.",
    },
}


class OfflineMcp:
    """MCP для синтетики: знает только SYN_GHOST, на остальные SYN_* — McpError.
    Реальные бумаги уходят в real (настоящий MCP), если он задан: синтетика не ходит в сеть."""

    def __init__(self, real=None):
        self.real = real

    def close(self):
        if self.real:
            self.real.close()

    def call(self, tool: str, args: dict):
        if self.real and not any(str(v).startswith("SYN_") for v in args.values()):
            return self.real.call(tool, args)
        if args.get("instrumentId") == "SYN_GHOST" and tool == "invest_get_share":
            return {"instrument": GHOST["instrument"]}
        if tool == "invest_get_asset" and args.get("id") == "SYN_ASSET_GHOST":
            return {"asset": GHOST["asset"]}
        if tool == "invest_get_brand" and args.get("id") == "SYN_BRAND_GHOST":
            return GHOST["brand"]
        raise McpError(f"{tool}: not found")


def simulate(seed: int = SEED) -> dict[str, np.ndarray]:
    """Дневные лог-доходности всех бумаг (ключ без префикса SYN_)."""
    rng = np.random.default_rng(seed)
    f = {k: rng.normal(0, v, DAYS) for k, v in VOL.items()}
    shock = np.zeros(DAYS, bool)
    for start, n in SHOCKS:
        shock[start : start + n] = True
    f["market"] = np.where(shock, rng.normal(-0.006, 0.05, DAYS), f["market"])

    def stock(beta, noise, **loads):
        r = beta * f["market"] + rng.normal(0.0003, noise, DAYS)
        return r + sum(g * f[k] for k, g in loads.items())

    r = {f"OIL{i}": stock(0.8, 0.011, oil=1.0) for i in range(1, 6)}
    r["SBER"] = stock(1.1, 0.012, banks=1.0, rate=-2)
    r["SBERP"] = r["SBER"] + rng.normal(0, 0.004, DAYS)
    r["VTB"] = stock(1.2, 0.012, banks=1.0, rate=-3)
    r["MET"] = stock(0.9, 0.012, metals=1.0)
    r["TECH"] = stock(1.2, 0.014, tech=1.0)
    r["NEWT"] = stock(1.4, 0.02, tech=1.2)
    r["HOLD"] = stock(1.0, 0.012, group=1.0)
    r["HTEL"] = stock(0.7, 0.01, group=0.6)
    r["HDEV"] = stock(1.0, 0.014, group=0.5, rate=-4)
    r["HTELB"] = -3 * f["rate"] + 0.05 * f["group"] + rng.normal(0.0004, 0.0006, DAYS)
    index = sum(w / 100 * r[p] for p, w in WEIGHTS.items())
    r["MARKET"] = index
    r["IDXA"] = index + rng.normal(0, 0.0007, DAYS)
    r["IDXB"] = index + rng.normal(0, NOISE["IDXB"], DAYS)
    r["CAPF"] = index + rng.normal(0, NOISE["CAPF"], DAYS)
    oil = np.mean([r[f"OIL{i}"] for i in range(1, 6)], axis=0)
    banks = (r["SBER"] + r["VTB"]) / 2
    r["DIVF"] = 0.35 * oil + 0.35 * banks + 0.3 * index + rng.normal(0, NOISE["DIVF"], DAYS)
    r["GOLD"] = f["gold"] - 0.15 * f["market"] + rng.normal(0.0002, 0.003, DAYS)
    r["MONEY"] = rng.normal(0.0006, 0.00003, DAYS)
    r["OFZ2"] = -2 * f["rate"] + rng.normal(0.0003, 0.0004, DAYS)
    r["OFZ8"] = -8 * f["rate"] + rng.normal(0.0003, 0.0006, DAYS)
    return r


def write(conn, seed: int = SEED) -> dict:
    """Удалить старую синтетику и записать новую. Возвращает число строк по таблицам."""
    for table, key in (
        ("instruments", "id"),
        ("brands", "uid"),
        ("candles", "instrument_id"),
        ("index_weights", "ticker"),
    ):
        conn.execute(f"DELETE FROM {table} WHERE {key} LIKE 'SYN\\_%' ESCAPE '\\'")
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, (name, company, sector, text) in BRANDS.items():
        conn.execute(
            "INSERT INTO brands VALUES (?, ?, ?, ?, ?, 'RU', 'synth', NULL, ?)",
            (f"SYN_BRAND_{key.upper()}", name, company, sector, text, stamp),
        )
    candles = 0
    for pid, r in simulate(seed).items():
        candles += write_paper(conn, pid, r, stamp)
    weights = [("SYNIDX", DATES[-1], f"SYN_{p}", float(w)) for p, w in WEIGHTS.items()]
    conn.executemany("INSERT INTO index_weights VALUES (?, ?, ?, ?)", weights)
    conn.commit()
    return {"instruments": len(PAPERS), "brands": len(BRANDS), "candles": candles}


def write_paper(conn, pid: str, r: np.ndarray, stamp: str) -> int:
    brand, kind, role, name, _ = PAPERS[pid]
    asset = f"Синтетический актив «{name}»"
    if role == "index_fund":
        asset = f"Паи БПИФ «{name}», индекс SYNIDX"
    dates = DATES[-SHORT_HISTORY:] if pid == "NEWT" else DATES
    r = r[-len(dates) :]
    close = 100 * np.exp(np.cumsum(r))
    open_ = np.concatenate([[100.0], close[:-1]])
    spread = np.abs(r) / 2 + 0.002
    high = np.maximum(open_, close) * (1 + spread)
    low = np.minimum(open_, close) * (1 - spread)
    volume = (1e6 * (1 + 20 * np.abs(r))).round()
    iid = f"SYN_{pid}"  # ticker = id: так веса SYNIDX сопоставляются с бумагами
    index_id = "SYNIDX" if role in ("index_fund", "market") else None
    issuer = BRANDS[brand][1] if kind in ("share", "bond") else None
    brand_uid = f"SYN_BRAND_{brand.upper()}" if brand else None
    row = [iid, iid, kind, role, index_id, name, asset, brand_uid, issuer, dates[0]]
    conn.execute(
        "INSERT INTO instruments (id, ticker, class_code, kind, role, index_id, name, asset_name, "
        "lot, currency, brand_uid, issuer, first_candle, maturity, source, updated_at) "
        "VALUES (?, ?, 'SYN', ?, ?, ?, ?, ?, 1, 'rub', ?, ?, ?, ?, 'synth', ?)",
        [*row, MATURITY.get(pid), stamp],
    )
    rows = zip(
        [iid] * len(dates),
        dates,
        *(np.round(x, 4).tolist() for x in (open_, high, low, close)),
        volume.tolist(),
    )
    conn.executemany("INSERT INTO candles VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    return len(dates)
