"""Командная строка `fm`. Ожидаемые ошибки печатаются одной строкой, без трейсбека."""

import argparse
import contextlib
import json
import sqlite3
import sys
import time
import tomllib
from collections import Counter
from pathlib import Path

import httpx

from . import config, db, ingest, iss, judge, judge_train, labeler, market, profiles, synth, texts
from .contract import VerdictRequest
from .engine import Engine, load_world, run_case
from .mcp import ALLOWED, Mcp, McpError

DEMO = Path(__file__).with_name("demo.toml")


def open_db() -> sqlite3.Connection:
    return db.connect(config.db_path())


def open_mcp(args) -> Mcp:
    return Mcp(config.token(), config.mcp_url(), verbose=args.verbose)


def write_synth(conn) -> dict:
    """Синтетика и её фейковая разметка: демо и проверки без laya и сети."""
    counts = synth.write(conn)
    labeler.label_all(conn, labeler.FakeLabeler(), synth=True)
    return counts


def cmd_synth(args) -> None:
    with contextlib.closing(open_db()) as conn:
        counts = write_synth(conn)
    print(f"синтетика записана в {config.db_path()}: {counts}")


def cmd_stats(args) -> None:
    with contextlib.closing(open_db()) as conn:
        print("\n".join(db.stats(conn)))


def make_engine(conn, synth_flag: bool) -> Engine:
    """Движок; MCP для бумаг не из базы: офлайн для синтетики, настоящий при заданном токене."""
    mcp = synth.OfflineMcp() if synth_flag else None
    if not synth_flag and config.get("TINVEST_TOKEN"):
        mcp = Mcp(config.token(), config.mcp_url())
    online = labeler.LayaLabeler() if labeler.laya_installed() else None
    if not judge.available():
        print(
            "ИИ-судья не подключён (uv sync --extra ml, fm judge train): вердикт по правилам",
            file=sys.stderr,
        )
    return Engine(
        conn, mcp=mcp, online=online, judge=judge.LayaJudge() if judge.available() else None
    )


def cmd_judge(args) -> int:
    if not labeler.laya_installed():
        print("установите: uv sync --extra ml")
        return 1
    run = judge_train.train if args.action == "train" else judge_train.evaluate
    run(config.db_path(), Path(args.out))
    return 0


def request(portfolio: dict, cash: float, buy: str, amount: float) -> VerdictRequest:
    positions = [{"instrument_id": i, "value_rub": v} for i, v in portfolio.items()]
    return VerdictRequest(portfolio={"positions": positions, "cash_rub": cash},
                          operation="buy", instrument_id=buy, amount_rub=amount)  # fmt: skip


def plaque(resp, buy: str, amount: float) -> str:
    lines = [
        f"{buy} на {texts.rub(amount)} → {resp.verdict} ({resp.severity})",
        f"  {resp.headline}",
    ]
    lines += [f"  • {f}" for f in resp.facts]
    if resp.diversification:
        b, a = resp.diversification["before"], resp.diversification["after"]
        parts = [f"{name} {texts.change(getattr(b, k), getattr(a, k), lambda x: texts.num(x, 1))}"
                 for k, name in (("factors", "факторы"), ("issuers", "эмитенты"), ("prices", "цены"))]  # fmt: skip
        lines.append("  диверсификация: " + "; ".join(parts))
    if resp.flags:
        lines.append("  флаги: " + ", ".join(resp.flags))
    return "\n".join(lines)


def cmd_demo(args) -> int:
    synth_flag, misses = not args.real, 0
    with contextlib.closing(open_db()) as conn:
        if synth_flag:
            write_synth(conn)
        engine = make_engine(conn, synth_flag)
        for d in tomllib.loads(DEMO.read_text())["demo"]:
            if (d["set"] == "synth") != synth_flag:
                continue
            portfolio, cash = dict(d["portfolio"]), d["cash"]
            print(f"\n== {d['name']}")
            for (buy, amount), want in zip(d["steps"], d["expect"]):
                resp = engine.verdict(request(portfolio, cash, buy, amount))
                print(plaque(resp, buy, amount))
                if want != "*" and resp.verdict not in ([want] if isinstance(want, str) else want):
                    print(f"  ! ожидался {want}")
                    misses += 1
                portfolio[buy], cash = portfolio.get(buy, 0) + amount, max(0, cash - amount)
    return 1 if misses else 0


def cmd_verdict(args) -> None:
    folio = json.loads(Path(args.portfolio).read_text())
    req = VerdictRequest.model_validate({"portfolio": folio, "operation": "buy",
                                         "instrument_id": args.buy, "amount_rub": args.amount})  # fmt: skip
    with contextlib.closing(open_db()) as conn:
        engine = make_engine(conn, args.buy.startswith("SYN_"))
        resp = engine.verdict(req)
        ids = [p.instrument_id for p in req.portfolio.positions] + [args.buy]
        short = engine.short_history(ids, args.buy.startswith("SYN_"))
    if args.format == "json":
        print(resp.model_dump_json(indent=2))
        return
    print(plaque(resp, args.buy, args.amount))
    print("\n".join(texts.render_details(resp, short)))


def cmd_eval(args) -> int:
    cases = tomllib.loads(Path(args.cases).read_text())["case"]
    cases = [c for c in cases if args.set in ("all", c["set"])]
    conn = db.connect(":memory:")
    write_synth(conn)
    engine = Engine(conn, mcp=synth.OfflineMcp())
    matrix, total, missed, times = Counter(), Counter(), Counter(), []
    for case in cases:
        resp, problems = run_case(engine, case)
        want = case.get("verdict", "*")
        matrix[("/".join(want) if isinstance(want, list) else want, resp.verdict)] += 1
        total[case["set"]] += 1
        times.append(resp.trace.latency_ms)
        if problems:
            missed[case["set"]] += 1
            print(f"  ✗ {case['id']}: {'; '.join(problems)}. Почему ожидалось: {case['why']}")
    print("ожидалось → получено:")
    for (want, got), n in sorted(matrix.items()):
        print(
            f"  {want:<32} → {got:<24} {n}{'' if got in want.split('/') or want == '*' else '  ✗'}"
        )
    for name, n in total.items():
        print(f"{name}: {n - missed[name]} из {n}")
    times.sort()
    print(
        f"время вердикта: p50 {times[len(times) // 2]} мс, p95 {times[int(len(times) * 0.95)]} мс"
    )
    return 1 if missed["control"] or missed["labeled"] > 1 else 0


def cmd_label(args) -> int:
    if not labeler.laya_installed():
        print("установите: uv sync --extra ml")
        return 1
    started = time.monotonic()
    with contextlib.closing(open_db()) as conn:
        counts = labeler.label_all(conn, labeler.LayaLabeler(), synth=False)
    print(f"laya: профили {counts['factor']}, пары фондов {counts['duplicate']}, "
          f"время {time.monotonic() - started:.1f} с")  # fmt: skip
    return 0


def world(conn, synth_flag: bool):
    market_id = db.market_id(conn, "SYNIDX" if synth_flag else "IMOEX")
    if not market_id:
        raise config.ConfigError("нет свечей рынка: fm synth или fm ingest")
    return load_world(conn, synth_flag, market_id)


def cmd_explain(args) -> None:
    iid = args.id
    with contextlib.closing(open_db()) as conn:
        w = world(conn, iid.startswith("SYN_"))
    if iid not in w.u.info:
        raise config.ConfigError(f"{iid} нет в базе")
    u, m, row = w.u, w.m, w.u.info[iid]
    profile, source = u.profiles[iid]
    print(f"{iid} ({row['kind']}, {row['role']}): {row['name']}")
    print(
        f"эмитент: {row['issuer'] or '—'}; бренд: {row['brand'] or '—'}, сектор {row['sector'] or '—'}"
    )
    print(
        f"профиль ({source}): " + ", ".join(f"{texts.factor(f)} {v:.2f}" for f, v in top(profile))
    )
    if row["kind"] == "etf" and profiles.comp_key(row) in u.members:
        day, parts = u.members[profiles.comp_key(row)]
        shown = ", ".join(f"{k} {texts.pct(100 * v)}" for k, v in top(parts, 12))
        print(f"состав {profiles.comp_key(row)} на {day}: {shown}")
    key = (row["issuer"] or "").casefold()
    for g in profiles.read_csv("groups.csv"):
        if key and g["issuer"].casefold() == key:
            print(
                f"группа: {g['group_name']} ({g['type']}, проверено: {g['verified']}, {g['source']})"
            )
    print(f"история: {market.history(m, iid)} будней")
    pairs = {j: market.pair(m, iid, j) for j in u.info if j != iid}
    best = top({j: p["corr"] for j, p in pairs.items() if p and p["corr"] is not None}, 5)
    for j, corr in best:
        print(
            f"  корреляция с {j}: {texts.num(corr)}, расхождение {texts.pct(100 * pairs[j]['te'], 0)}"
        )
    falls = {j: market.shocks(m, iid, j, w.worst) for j, _ in best}
    for j, s in falls.items():
        if s:
            print(f"  шоки с {j}: падали вместе {s['both_fell_n']} из {s['worst_n']}, "
                  f"корреляция в худшие дни {texts.num(s['corr_worst'] or 0)}")  # fmt: skip
    for name, start, end in w.episodes:
        value, why = market.episode(m, iid, start, end)
        print(f"  {name}: {why or texts.pct(100 * value, 0)}")


def top(d: dict, n: int | None = None) -> list:
    return sorted(d.items(), key=lambda kv: -kv[1])[:n]


def cmd_audit(args) -> None:
    with contextlib.closing(open_db()) as conn:
        w = world(conn, args.synth)
    u, m = w.u, w.m
    show = lambda title, ids: print(f"{title} ({len(ids)}): {', '.join(sorted(ids)) or '—'}")  # noqa: E731
    show(
        "без эмитента",
        [i for i, r in u.info.items() if r["kind"] in ("share", "bond") and not r["issuer"]],
    )
    show("без сектора бренда", [i for i, r in u.info.items() if not r["sector"]])
    show("профиль fallback", [i for i, (_, s) in u.profiles.items() if s == "fallback"])
    show("меньше 120 будней истории", [i for i in u.info if market.history(m, i) < 120])
    unverified = [f"{g['group_id']}:{g['issuer']}" for g in profiles.read_csv("groups.csv")
                  if g["verified"] != "true"]  # fmt: skip
    show("непроверенные связи групп", unverified)
    for index_id, (day, parts) in u.members.items():
        print(
            f"{index_id} на {day}: вселенная покрывает {texts.pct(100 * (1 - parts.get(profiles.INDEX_REST, 0)))} веса"
        )
    print("пары акций с corr ≥ 0,9 без связи по слоям:")
    shares = sorted(i for i, r in u.info.items() if r["kind"] == "share")
    groups = {g["issuer"].casefold(): g["group_id"] for g in u.groups}
    for k, a in enumerate(shares):
        for b in shares[k + 1 :]:
            ia, ib = ((u.info[x]["issuer"] or x).casefold() for x in (a, b))
            p = market.pair(m, a, b)
            if (
                p
                and (p["corr"] or 0) >= 0.9
                and ia != ib
                and groups.get(ia, a) != groups.get(ib, b)
            ):
                print(f"  {a} / {b}: {texts.num(p['corr'])}")


def cmd_check(args) -> int:
    with open_mcp(args) as client:
        missing = sorted(ALLOWED - set(client.tools()))
        print(f"MCP {client.url}: рукопожатие ok")
    print(f"нет на сервере: {', '.join(missing)}" if missing else "все 9 инструментов на месте")
    return 1 if missing else 0


def cmd_ingest(args) -> int:
    only = set(args.only.split(",")) if args.only else None
    rows = ingest.load_universe(only=only)
    if only and len(rows) != len(only):
        unknown = only - {r["id"] for r in rows}
        raise config.ConfigError(f"нет в universe.csv: {', '.join(sorted(unknown))}")
    print(f"загрузка {len(rows)} бумаг с {args.since}")
    with open_mcp(args) as client, contextlib.closing(open_db()) as conn:
        s = ingest.run(client, conn, rows, since=args.since)
    print(f"бумаги {s['instruments']}, новые бренды {s['brands']}, новые свечи {s['candles']}, "
          f"ошибки {len(s['errors'])}, время {s['seconds']} с")  # fmt: skip
    for err in s["errors"]:
        print(f"  {err}")
    return 1 if s["errors"] and not s["instruments"] else 0


def cmd_weights(args) -> None:
    rows = iss.fetch_weights()
    if not rows:
        raise config.ConfigError("ISS вернул пустой список весов IMOEX, попробуйте позже")
    with contextlib.closing(open_db()) as conn:
        iss.save_weights(conn, rows)
    print(f"IMOEX: {len(rows)} бумаг на {rows[0][1]}, сумма весов {sum(r[3] for r in rows):.2f}")


def cmd_call(args) -> None:
    try:
        params = json.loads(args.json)
    except json.JSONDecodeError as e:
        raise config.ConfigError(f"аргументы не JSON: {e}") from None
    print(json.dumps(open_mcp(args).call(args.tool, params), ensure_ascii=False, indent=2))


def cmd_find(args) -> None:
    query = {"query": args.query, "responseView": ["IDENTIFIERS", "STATIC_DATA"]}
    found = open_mcp(args).call("invest_find_instrument", query).get("instruments", [])
    for i in found:
        kind = i.get("instrumentKind", "").removeprefix("INSTRUMENT_TYPE_").lower()
        print(f"{i.get('ticker')}_{i.get('classCode')}\t{kind}\t{i.get('name')}")
    if not found:
        print("ничего не найдено")


def cmd_reset(args) -> None:
    path = config.db_path()
    path.unlink(missing_ok=True)
    print(f"удалено: {path}")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", help="печатать вызовы MCP")
    parser = argparse.ArgumentParser(
        prog="fm", description="Фактор-минус: плашка о ложной диверсификации"
    )
    sub = parser.add_subparsers(required=True, metavar="КОМАНДА")

    def add(name, func, text):
        p = sub.add_parser(name, help=text, parents=[common])
        p.set_defaults(func=func)
        return p

    p = add("demo", cmd_demo, "плашки демо-портфелей; без токена и сети на синтетике")
    p.add_argument("--real", action="store_true", help="реальная база data/fm.sqlite")
    p = add("verdict", cmd_verdict, "вердикт по портфелю из JSON и покупке")
    p.add_argument("--portfolio", required=True, help='JSON: {"positions": [...], "cash_rub": 0}')
    p.add_argument("--buy", required=True)
    p.add_argument("--amount", type=float, default=50000)
    p.add_argument("--format", choices=["text", "json"], default="text")
    p = add("eval", cmd_eval, "прогнать эталонные кейсы на синтетике")
    p.add_argument("--set", choices=["control", "labeled", "all"], default="all")
    p.add_argument("--cases", default="tests/cases.toml")
    add("label", cmd_label, "разметить описания через laya (uv sync --extra ml)")
    p = add("judge", cmd_judge, "ИИ-судья: обучить головы laya или оценить на контроле")
    p.add_argument("action", choices=["train", "eval"])
    p.add_argument("--out", default=str(judge.HEADS), help="папка голов")
    p = add("explain", cmd_explain, "все связи бумаги по слоям")
    p.add_argument("id")
    p = add("audit", cmd_audit, "сводка по вселенной: что не определилось и почему")
    p.add_argument("--synth", action="store_true", help="синтетика вместо реальной базы")
    add("synth", cmd_synth, "записать синтетический рынок в базу")
    add("check", cmd_check, "рукопожатие с MCP и наличие 9 инструментов")
    p = add("ingest", cmd_ingest, "загрузить вселенную из MCP")
    p.add_argument("--only", help="через запятую: SBER_TQBR,TMOS_TQBR")
    p.add_argument("--since", default="2020-01-01", help="первая дата свечей")
    add("weights", cmd_weights, "веса IMOEX из ISS Мосбиржи")
    add("stats", cmd_stats, "строки по таблицам, real и synth")
    p = add("call", cmd_call, "сырой ответ инструмента MCP (только белый список)")
    p.add_argument("tool")
    p.add_argument("json", nargs="?", default="{}")
    p = add("find", cmd_find, "найти бумагу, чтобы пополнить universe.csv")
    p.add_argument("query")
    add("reset", cmd_reset, "удалить базу")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except (config.ConfigError, McpError) as e:
        print(f"ошибка: {e}", file=sys.stderr)
    except httpx.HTTPError as e:
        print(f"ошибка сети: {e}", file=sys.stderr)
    except sqlite3.Error as e:
        print(f"ошибка базы данных: {e}", file=sys.stderr)
    except (ValueError, OSError) as e:
        print(f"ошибка: {e}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
