"""Ряды цен: лог-закрытия по будням рынка в одной матрице, корреляции, худшие дни, эпизоды."""

from typing import NamedTuple

import numpy as np

from . import rules


class Market(NamedTuple):
    market: str  # id рынка: IMOEX_TQBR или SYN_MARKET
    dates: np.ndarray  # будни рынка с rules.WORST_SINCE, YYYY-MM-DD
    col: dict  # id бумаги → столбец
    logp: np.ndarray  # (дни × бумаги) лог-закрытия, NaN — свечи нет
    r1: np.ndarray  # дневные лог-доходности (дни − 1 × бумаги)
    r2: np.ndarray  # двухдневные за последние WINDOW будней (WINDOW / 2 × бумаги)


def load(conn, market_id: str, since: str = rules.WORST_SINCE) -> Market:
    """Свечи будней по календарю рынка. Синтетика и реальные бумаги не смешиваются."""
    synth = market_id.startswith("SYN_")
    rows = conn.execute(
        "SELECT instrument_id, date, close FROM candles WHERE date >= ? AND close > 0 "
        "AND strftime('%w', date) NOT IN ('0', '6') "
        "AND (instrument_id LIKE 'SYN\\_%' ESCAPE '\\') = ?",
        (since, synth),
    ).fetchall()
    dates = sorted({d for iid, d, _ in rows if iid == market_id})
    if not dates:
        raise ValueError(f"нет свечей рынка {market_id}: fm ingest или fm synth")
    col = {iid: k for k, iid in enumerate(sorted({r[0] for r in rows}))}
    row = {d: k for k, d in enumerate(dates)}
    logp = np.full((len(dates), len(col)), np.nan)
    for iid, d, close in rows:
        if d in row:
            logp[row[d], col[iid]] = np.log(close)
    grid = logp[::-1][: rules.WINDOW + 1 : rules.HORIZON][::-1]
    return Market(
        market_id, np.array(dates), col, logp, np.diff(logp, axis=0), np.diff(grid, axis=0)
    )


def corr(x, y) -> float | None:
    if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1])


def resid(x, mk):
    """Остаток после вычета бета × рынок, бета на тех же днях."""
    var = np.var(mk)
    return x - (np.cov(x, mk, bias=True)[0, 1] / var if var else 0) * mk


def history(m: Market, iid: str) -> int:
    """Число будней со свечой; 0, если бумаги нет в матрице."""
    return int((~np.isnan(m.logp[:, m.col[iid]])).sum()) if iid in m.col else 0


def pair(m: Market, a: str, b: str) -> dict | None:
    """corr, corr_resid и te = std(rₐ − r_b) / std(r_b) на двухдневных доходностях.

    None, если общих будней в окне меньше MIN_COMMON.
    """
    if a not in m.col or b not in m.col:
        return None
    la, lb = m.logp[-rules.WINDOW :, m.col[a]], m.logp[-rules.WINDOW :, m.col[b]]
    common = int((~np.isnan(la) & ~np.isnan(lb)).sum())
    x, y, mk = (m.r2[:, m.col[i]] for i in (a, b, m.market))
    ok = ~np.isnan(x) & ~np.isnan(y) & ~np.isnan(mk)
    if common < rules.MIN_COMMON or ok.sum() < 3:
        return None
    x, y, mk = x[ok], y[ok], mk[ok]
    te = float(np.std(x - y) / np.std(y)) if np.std(y) else None
    return {"corr": corr(x, y), "corr_resid": corr(resid(x, mk), resid(y, mk)), "te": te,
            "common": common}  # fmt: skip


def worst(m: Market) -> np.ndarray:
    """Маска строк r1: 5% будней рынка с самой низкой доходностью."""
    mk = m.r1[:, m.col[m.market]]
    return ~np.isnan(mk) & (mk <= np.nanquantile(mk, rules.WORST_SHARE))


def shocks(m: Market, a: str, b: str, worst_days: np.ndarray) -> dict | None:
    """Совместное падение в худшие дни рынка; None, если общих худших дней меньше MIN_WORST."""
    if a not in m.col or b not in m.col:
        return None
    x, y, mk = (m.r1[:, m.col[i]] for i in (a, b, m.market))
    ok = ~np.isnan(x) & ~np.isnan(y)
    w, normal = ok & worst_days, ok & ~worst_days & ~np.isnan(mk)
    if w.sum() < rules.MIN_WORST:
        return None
    return {
        "worst_n": int(w.sum()),
        "both_fell_n": int((w & (x < 0) & (y < 0)).sum()),
        "corr_worst": corr(x[w], y[w]),
        "corr_normal": corr(x[normal], y[normal]),
        "resid_normal": corr(resid(x[normal], mk[normal]), resid(y[normal], mk[normal])),
    }


def episode(m: Market, iid: str, start: str, end: str) -> tuple[float | None, str | None]:
    """Закрытие последнего будня эпизода / закрытие последнего будня до начала − 1."""
    if iid not in m.col:
        return None, "no_history"
    p = m.logp[:, m.col[iid]]
    has = ~np.isnan(p)
    before = np.flatnonzero(has & (m.dates < start))
    inside = np.flatnonzero(has & (m.dates >= start) & (m.dates <= end))
    if not len(before) or not len(inside):
        return None, "no_history"
    return float(np.exp(p[inside[-1]] - p[before[-1]]) - 1), None


def portfolio_returns(m: Market, weights: dict) -> np.ndarray:
    """Двухдневные доходности портфеля; бумаги без данных в строке не участвуют."""
    ids = [i for i in weights if i in m.col]
    if not ids:
        return np.full(len(m.r2), np.nan)
    r = m.r2[:, [m.col[i] for i in ids]]
    w = np.array([weights[i] for i in ids]) * ~np.isnan(r)
    with np.errstate(invalid="ignore"):
        return np.nansum(r * w, axis=1) / w.sum(axis=1)


def portfolio_corr(m: Market, weights: dict, iid: str) -> float | None:
    """Корреляция бумаги с рядом портфеля (деньги не входят)."""
    if iid not in m.col or history(m, iid) < rules.MIN_COMMON:
        return None
    x, p = m.r2[:, m.col[iid]], portfolio_returns(m, weights)
    ok = ~np.isnan(x) & ~np.isnan(p)
    return corr(x[ok], p[ok])


def equivalent(m: Market, weights: dict) -> tuple[float | None, list[str]]:
    """(Σ wᵢσᵢ / σₚ)²: как сколько независимых бумаг колеблется портфель.

    Бумаги с историей меньше MIN_COMMON будней не входят и возвращаются вторым элементом.
    """
    skipped = [i for i in weights if history(m, i) < rules.MIN_COMMON]
    ids = [i for i in weights if i not in skipped and weights[i] > 0]
    if not ids:
        return None, skipped
    r = m.r2[:, [m.col[i] for i in ids]]
    r = r[~np.isnan(r).any(axis=1)]
    w = np.array([weights[i] for i in ids]) / sum(weights[i] for i in ids)
    sigma_p = np.std(r @ w)
    if len(r) < 3 or not sigma_p:
        return None, skipped
    return float((w @ np.std(r, axis=0) / sigma_p) ** 2), skipped
