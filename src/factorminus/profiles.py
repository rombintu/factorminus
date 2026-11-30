"""Профили бумаг по факторам, составы индексных фондов, сквозные доли эмитентов, группы."""

import csv
from pathlib import Path
from typing import NamedTuple

from . import db, rules

HERE = Path(__file__).parent
INDEX_REST = "прочие бумаги индекса или фонда"  # часть состава вне вселенной, профиль other


class Universe(NamedTuple):
    info: dict  # id → строка instruments + sector, company, description бренда
    profiles: dict  # id → (профиль {фактор: доля, сумма 1}, источник)
    members: dict  # index_id → (дата весов, {id или INDEX_REST: доля 0..1})
    groups: list  # строки groups.csv, которые можно показывать (verified=true)
    overrides: dict  # instrument_id → {фактор: доля}: ручные профили из overrides.csv


def read_csv(name: str) -> list[dict]:
    with open(HERE / name, newline="") as f:
        return list(csv.DictReader(f))


def load(conn, synth: bool) -> Universe:
    sql = (
        "SELECT i.*, b.name AS brand, b.sector, b.company, b.description FROM instruments i "
        "LEFT JOIN brands b ON b.uid = i.brand_uid "
        "WHERE (i.id LIKE 'SYN\\_%' ESCAPE '\\') = ? AND i.kind != 'index'"
    )
    info = {r["id"]: dict(r) for r in conn.execute(sql, (synth,))}
    members = compositions(conn, info)
    overrides = {}
    for r in read_csv("overrides.csv"):
        overrides.setdefault(r["instrument_id"], {})[r["factor"]] = float(r["share"])
    labels = db.labels(conn)
    profiles = {}
    for iid in info:
        profiles[iid] = profile(info[iid], info, members, overrides, labels)
    groups = [g for g in read_csv("groups.csv") if g["verified"] == "true"]
    return Universe(info, profiles, members, groups, overrides)


def compositions(conn, info: dict) -> dict:
    """Веса индексов, нормированные к 1. Бумаги вне вселенной — в INDEX_REST."""
    out = {}
    for index_id in {r["index_id"] for r in info.values() if r["role"] == "index_fund"}:
        day, rows = db.index_members(conn, index_id)
        total = sum(w for _, _, w in rows)
        if not rows or not total:
            continue
        parts = {}
        for iid, _, w in rows:
            key = iid if iid in info else INDEX_REST
            parts[key] = parts.get(key, 0.0) + w / total
        out[index_id] = (day, parts)
    return {**out, **fund_holdings(info)}


def fund_holdings(info: dict) -> dict:
    """Составы фондов из официального раскрытия УК (fund_holdings.csv), ключ — id фонда.

    «@фактор» — класс активов без эмитента (золото, РЕПО, ОФЗ вне вселенной). Остаток до 100%
    и бумаги вне вселенной — INDEX_REST."""
    by_ticker = {r["ticker"]: i for i, r in info.items() if r["kind"] == "share"}
    out = {}
    for h in read_csv("fund_holdings.csv"):
        if h["fund_id"] in info:
            key = (
                h["ticker"]
                if h["ticker"].startswith("@")
                else by_ticker.get(h["ticker"], INDEX_REST)
            )
            day, parts = out.setdefault(h["fund_id"], (h["as_of"], {}))
            parts[key] = parts.get(key, 0.0) + float(h["weight"]) / 100
    for _, parts in out.values():
        total = sum(parts.values())
        if total < 1:
            parts[INDEX_REST] = parts.get(INDEX_REST, 0.0) + 1 - total
        for k in parts:
            parts[k] /= max(total, 1.0)
    return out


def comp_key(row: dict) -> str:
    """Ключ состава в Universe.members: индекс у индексного фонда, свой id у остальных."""
    return row["index_id"] if row["role"] == "index_fund" else row["id"]


def profile(row: dict, info: dict, members: dict, overrides: dict, labels: dict):
    """(профиль, источник) по приоритету: override, role, composition, sector, laya, fallback."""
    iid, role = row["id"], row["role"]
    if iid in overrides:
        return overrides[iid], "override"
    if role in rules.ROLE_FACTOR:
        return {rules.ROLE_FACTOR[role]: 1.0}, "role"
    if role == "corp_bond":
        own = issuer_profile(row, info, overrides)
        return mix({"rate": 0.5}, {f: 0.5 * s for f, s in own.items()}), "role"
    if row["kind"] == "etf" and comp_key(row) in members:
        _, parts = members[comp_key(row)]
        total = {}
        for m, w in parts.items():
            sub = {"other": 1.0} if m == INDEX_REST else {m[1:]: 1.0} if m[0] == "@" else None
            sub = sub or profile(info[m], info, {}, overrides, {})[0]
            total = mix(total, {f: s * w for f, s in sub.items()})
        return total, "composition"
    if row["kind"] == "share" and row["sector"] in rules.SECTOR_FACTOR:
        return {rules.SECTOR_FACTOR[row["sector"]]: 1.0}, "sector"
    label = labels.get(("factor", iid)) or {}
    if label.get("profile"):
        return label["profile"], "laya"
    return {"other": 1.0}, "fallback"


def issuer_profile(row: dict, info: dict, overrides: dict) -> dict:
    """Профиль эмитента облигации: профиль его акции (с ручным), иначе сектор бренда облигации."""
    key = (row["issuer"] or "").casefold()
    shares = [r for r in info.values() if r["kind"] == "share" and key
              and (r["issuer"] or "").casefold() == key]  # fmt: skip
    if shares:
        return profile(shares[0], info, {}, overrides, {})[0]
    return {rules.SECTOR_FACTOR.get(row["sector"], "other"): 1.0}


def mix(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, 0.0) + v
    return out


def exposures(u: Universe, positions: dict, cash: float) -> dict:
    """Доли портфеля в % от всего объёма с деньгами: факторы, эмитенты сквозь фонды, группы."""
    total = sum(positions.values()) + cash
    factors = {"cash": 100 * cash / total} if cash else {}
    issuers, via, names, spread, unknown = {}, {}, {}, {}, []
    for iid, value in positions.items():
        share, row = 100 * value / total, u.info[iid]
        factors = mix(factors, {f: share * s for f, s in u.profiles[iid][0].items()})
        parts = u.members.get(comp_key(row)) if row["kind"] == "etf" else None
        if parts:
            for m, w in parts[1].items():
                if m[0] == "@":
                    continue  # золото, деньги, ОФЗ вне вселенной — не эмитенты
                name = INDEX_REST if m == INDEX_REST else u.info[m]["issuer"]
                add(issuers if m != INDEX_REST else spread, names, name, share * w)
                if m != INDEX_REST:
                    add(via, names, name, share * w)
        elif row["issuer"] and row["role"] != "ofz":
            add(issuers, names, row["issuer"], share)
        else:  # госдолг и фонды без состава: в эмитентах не участвуют
            add(spread, names, row["issuer"] or iid, share)
            if row["kind"] == "etf" and row["role"] not in rules.ROLE_FACTOR:
                unknown.append(iid)
    groups = {}
    for g in u.groups:
        groups[g["group_id"]] = groups.get(g["group_id"], 0.0) + issuers.get(
            g["issuer"].casefold(), 0.0
        )
    show = lambda d: {names[k]: v for k, v in d.items()}  # noqa: E731
    return {"factors": factors, "issuers": show(issuers), "via_funds": show(via),
            "groups": groups, "unknown": unknown, "spread": show(spread)}  # fmt: skip


def add(d: dict, names: dict, name: str, value: float) -> None:
    key = name.casefold()
    names.setdefault(key, name)
    d[key] = d.get(key, 0.0) + value


def diversity(e: dict) -> dict:
    """1 / Σ доля² по факторам и по эмитентам; деньги и «прочее» в факторах не входят."""
    # «прочее» — неизвестный риск, а не отдельный фактор: иначе неразмеченный фонд «разносит» риск
    factors = [v for k, v in e["factors"].items() if k not in rules.NOT_RISK]
    # Фонд без состава — не отдельный эмитент: иначе покупка скрытого дубля «разносит» риск.
    issuers = [
        *e["issuers"].values(),
        *(v for k, v in e["spread"].items() if k not in e["unknown"]),
    ]
    return {"factors": inverse_hhi(factors), "issuers": inverse_hhi(issuers)}


def inverse_hhi(values: list) -> float | None:
    total = sum(values)
    return 1 / sum((v / total) ** 2 for v in values) if total else None


def label_targets(u: Universe) -> list[str]:
    """Бумаги, профиль которых решает laya: правило 5 (активные фонды, бумаги без бренда)."""
    return [i for i, (_, source) in u.profiles.items() if source in ("laya", "fallback")]


def text(row: dict) -> str:
    """Описание бумаги для laya: название, актив, описание бренда."""
    return ". ".join(x for x in (row["name"], row["asset_name"], row["description"]) if x)
