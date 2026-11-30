"""Командная строка `fm`. Ожидаемые ошибки печатаются одной строкой, без трейсбека."""

import argparse
import contextlib
import json
import sqlite3
import sys
import tomllib
from pathlib import Path

import httpx

from . import config, db, ingest, iss, judge, judge_train, labeler, synth, texts
from .contract import VerdictRequest, buy_request
from .engine import Engine, expected
from .mcp import ALLOWED, Mcp, McpError

DEMO = Path(__file__).with_name("demo.toml")


def open_db() -> sqlite3.Connection:
    return db.connect(config.db_path())


def open_mcp() -> Mcp:
    return Mcp(config.token(), config.mcp_url())


def cmd_synth(args) -> None:
    with contextlib.closing(open_db()) as conn:
        counts = labeler.write_synth(conn)
    print(f"синтетика записана в {config.db_path()}: {counts}")


def make_engine(conn, synth_flag: bool) -> Engine:
    """Движок; MCP для бумаг не из базы: офлайн для синтетики, настоящий при заданном токене."""
    mcp = synth.OfflineMcp() if synth_flag else None
    if not synth_flag and config.get("TINVEST_TOKEN"):
        mcp = open_mcp()
    if not judge.available():
        note = "ИИ-судья не подключён (uv sync --extra ml, fm judge train): вердикт по правилам"
        print(note, file=sys.stderr)
        return Engine(conn, mcp=mcp, worlds=(synth_flag,))
    return Engine(conn, mcp=mcp, judge=judge.LayaJudge(), worlds=(synth_flag,))


def cmd_judge(args) -> int:
    if not judge.installed():
        print("установите: uv sync --extra ml")
        return 1
    if args.action == "eval":
        judge_train.evaluate(config.db_path(), Path(args.out))
    else:
        judge_train.train(config.db_path(), Path(args.out))
    return 0


def plaque(resp, buy: str, amount: float) -> str:
    who = f"{resp.severity}; решил: {resp.trace.echelon}"
    lines = [f"{buy} на {texts.rub(amount)} → {resp.verdict} ({who})", f"  {resp.headline}"]
    lines += [f"  • {f}" for f in resp.facts]
    if resp.diversification:
        b, a = resp.diversification["before"], resp.diversification["after"]
        names = (("factors", "факторы"), ("issuers", "эмитенты"), ("prices", "цены"))
        parts = [f"{name} {texts.change(getattr(b, k), getattr(a, k), 1)}" for k, name in names]
        lines.append("  диверсификация: " + "; ".join(parts))
    if resp.flags:
        lines.append("  флаги: " + ", ".join(resp.flags))
    return "\n".join(lines)


def demo_steps(engine: Engine, d: dict) -> int:
    """Плашки одного демо-портфеля; число шагов, где вердикт не совпал с ожиданием."""
    portfolio, cash, misses = dict(d["portfolio"]), d["cash"], 0
    print(f"\n== {d['name']}")
    for (buy, amount), raw in zip(d["steps"], d["expect"]):
        want = expected(raw, engine.judge is not None)
        resp = engine.verdict(buy_request(portfolio, cash, buy, amount))
        print(plaque(resp, buy, amount))
        if want != "*" and resp.verdict not in ([want] if isinstance(want, str) else want):
            print(f"  ! ожидался {want}")
            misses += 1
        portfolio[buy] = portfolio.get(buy, 0) + amount
        cash = max(0, cash - amount)
    return misses


def cmd_demo(args) -> int:
    synth_flag, misses = not args.real, 0
    with contextlib.closing(open_db()) as conn:
        if synth_flag:
            labeler.write_synth(conn)
        with contextlib.closing(make_engine(conn, synth_flag)) as engine:
            for d in tomllib.loads(DEMO.read_text())["demo"]:
                if (d["set"] == "synth") == synth_flag:
                    misses += demo_steps(engine, d)
    return 1 if misses else 0


def cmd_verdict(args) -> None:
    folio = json.loads(Path(args.portfolio).read_text())
    req = {"portfolio": folio, "operation": "buy", "instrument_id": args.buy}
    req = VerdictRequest.model_validate(req | {"amount_rub": args.amount})
    with contextlib.closing(open_db()) as conn:
        with contextlib.closing(make_engine(conn, args.buy.startswith("SYN_"))) as engine:
            resp = engine.verdict(req)
    if args.format == "json":
        print(resp.model_dump_json(indent=2))
    else:
        print(plaque(resp, args.buy, args.amount))


def cmd_check(args) -> int:
    with open_mcp() as client:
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
    with open_mcp() as client, contextlib.closing(open_db()) as conn:
        s = ingest.run(client, conn, rows, since=args.since)
    counts = f"бумаги {s['instruments']}, новые бренды {s['brands']}, новые свечи {s['candles']}"
    print(f"{counts}, ошибки {len(s['errors'])}, время {s['seconds']} с")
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


def build_parser() -> argparse.ArgumentParser:
    about = "Фактор-минус: плашка о ложной диверсификации"
    parser = argparse.ArgumentParser(prog="fm", description=about)
    sub = parser.add_subparsers(required=True, metavar="КОМАНДА")

    def add(name, func, text):
        p = sub.add_parser(name, help=text)
        p.set_defaults(func=func)
        return p

    p = add("demo", cmd_demo, "плашки демо-портфелей; без токена и сети на синтетике")
    p.add_argument("--real", action="store_true", help="реальная база data/fm.sqlite")
    p = add("verdict", cmd_verdict, "вердикт по портфелю из JSON и покупке")
    p.add_argument("--portfolio", required=True, help='JSON: {"positions": [...], "cash_rub": 0}')
    p.add_argument("--buy", required=True)
    p.add_argument("--amount", type=float, default=50000)
    p.add_argument("--format", choices=["text", "json"], default="text")
    p = add("judge", cmd_judge, "ИИ-судья: обучить головы laya или оценить на контроле")
    p.add_argument("action", choices=["train", "eval"])
    p.add_argument("--out", default=str(judge.HEADS), help="папка голов")
    add("synth", cmd_synth, "записать синтетический рынок в базу")
    add("check", cmd_check, "рукопожатие с MCP и наличие 9 инструментов")
    p = add("ingest", cmd_ingest, "загрузить вселенную из MCP")
    p.add_argument("--only", help="через запятую: SBER_TQBR,TMOS_TQBR")
    p.add_argument("--since", default="2020-01-01", help="первая дата свечей")
    add("weights", cmd_weights, "веса IMOEX из ISS Мосбиржи")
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
