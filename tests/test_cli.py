import json
import re
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest

from factorminus import cli, config, iss, mcp

ROOT = Path(__file__).parents[1]


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("тест не должен ходить в сеть")

    monkeypatch.setattr(httpx.Client, "send", refuse)


def test_demo_prints_plaques_without_token_and_network(tmp_path, capsys, no_network):
    assert cli.main(["demo"]) == 0
    assert (tmp_path / "data" / "fm.sqlite").exists()
    out = capsys.readouterr().out
    first = out.split("==")[1]
    assert "duplicate" in first and "повторяет тот же индекс" in first


def test_verdict_json_and_text(tmp_path, capsys, no_network):
    assert cli.main(["synth"]) == 0
    folio = tmp_path / "p.json"
    positions = [{"instrument_id": "SYN_IDXA", "value_rub": 900000}]
    folio.write_text(json.dumps({"positions": positions, "cash_rub": 100000}))
    args = ["verdict", "--portfolio", str(folio), "--buy", "SYN_IDXB", "--amount", "50000"]
    capsys.readouterr()
    assert cli.main([*args, "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["verdict"] == "duplicate" and data["trace"]["rules_fired"][0] == "same_index"
    assert cli.main(args) == 0
    assert "Факторы:" in capsys.readouterr().out


def test_eval_control_set(capsys, no_network):
    assert cli.main(["eval", "--set", "control", "--cases", str(ROOT / "tests/cases.toml")]) == 0
    out = capsys.readouterr().out
    assert "10 из 10" in out and "p95" in out


def test_label_without_laya_is_one_line(monkeypatch, capsys, no_network):
    monkeypatch.setattr(cli.labeler, "laya_installed", lambda: False)
    assert cli.main(["label"]) == 1
    assert capsys.readouterr().out.strip() == "установите: uv sync --extra ml"


def test_explain_and_audit_on_synth(capsys, no_network):
    assert cli.main(["synth"]) == 0
    assert cli.main(["explain", "SYN_IDXA"]) == 0
    out = capsys.readouterr().out
    assert "composition" in out and "SYN_SBER" in out and "SYN_IDXB" in out
    assert cli.main(["audit", "--synth"]) == 0
    out = capsys.readouterr().out
    assert "SYN_NEWT" in out and "SYNIDX" in out


def test_missing_token_is_friendly_error(capsys, no_network):
    assert cli.main(["ingest"]) == 1
    err = capsys.readouterr().err
    assert "TINVEST_TOKEN" in err and "Traceback" not in err


def test_call_outside_whitelist_is_rejected(monkeypatch, capsys, no_network):
    monkeypatch.setenv("TINVEST_TOKEN", "t.fake")
    assert cli.main(["call", "invest_create_order", "{}"]) == 1
    assert "белом списке" in capsys.readouterr().err


def test_empty_iss_weights_is_friendly_error(monkeypatch, capsys, no_network):
    monkeypatch.setattr(iss, "fetch_weights", lambda: [])
    assert cli.main(["weights"]) == 1
    assert "ISS" in capsys.readouterr().err


def test_db_error_is_friendly_error(monkeypatch, capsys, no_network):
    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli, "open_db", locked)
    assert cli.main(["stats"]) == 1
    err = capsys.readouterr().err
    assert "базы данных" in err and "Traceback" not in err


def test_no_token_in_git_files():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout
    pattern = re.compile(r"t\.[A-Za-z0-9_-]{80,}")
    leaked = [f for f in files.split() if (ROOT / f).is_file()
              and pattern.search((ROOT / f).read_text(errors="ignore"))]  # fmt: skip
    assert leaked == []


@pytest.mark.live
@pytest.mark.parametrize(
    "tool, args",
    [
        ("invest_find_instrument", {"query": "TMOS", "instrumentKind": "INSTRUMENT_TYPE_ETF"}),
        ("invest_get_share", {"instrumentId": "SBER_TQBR", "idType": "INSTRUMENT_ID_TYPE_ID"}),
        ("invest_get_etf", {"instrumentId": "TMOS_TQBR", "idType": "INSTRUMENT_ID_TYPE_ID"}),
        ("invest_get_bond", {"instrumentId": "RU000A101012_TQCB", "idType": "INSTRUMENT_ID_TYPE_ID"}),
        ("invest_get_currency", {"instrumentId": "USD000UTSTOM_CETS", "idType": "INSTRUMENT_ID_TYPE_ID"}),
        ("invest_get_asset", {"id": "41ee95a0-318f-49e1-bfe4-2c3f7c83fe21"}),
        ("invest_get_brand", {"id": "8be1bbf0-6035-42ec-9e02-a623887ee29e"}),
        ("invest_get_candles", {"instrumentId": "SBER_TQBR", "interval": "CANDLE_INTERVAL_DAY",
                                "limit": 5, "to": "2026-11-20T00:00:00Z"}),
        ("invest_get_risk_rates", {"instrumentId": ["SBER_TQBR"]}),
    ],
)  # fmt: skip
def test_live_tool_answers(monkeypatch, tool, args):
    monkeypatch.chdir(ROOT)  # токен из .env в корне репозитория
    client = mcp.Mcp(config.token(), config.mcp_url())
    assert client.call(tool, args)


ISS_REPLY = {"analytics": {
    "columns": ["indexid", "tradedate", "ticker", "shortnames", "secids", "weight"],
    "data": [["IMOEX", "2026-11-25", "SBER", "Сбербанк", "SBER", 14.82],
             ["IMOEX", "2026-11-25", "LKOH", "ЛУКОЙЛ", "LKOH", 13.1],
             ["IMOEX", "2026-11-25", "OTHER", "Прочие", "OTHER", 72.08]]}}  # fmt: skip


def test_iss_weights_parsed_in_percent():
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=ISS_REPLY))
    rows = iss.fetch_weights(transport)
    assert [r[2] for r in rows] == ["SBER", "LKOH", "OTHER"]
    assert {r[:2] for r in rows} == {("IMOEX", "2026-11-25")}
    assert sum(r[3] for r in rows) == pytest.approx(100, abs=0.5)


@pytest.mark.parametrize("loaded, code", [(0, 1), (3, 0)])
def test_ingest_exit_code(monkeypatch, capsys, no_network, loaded, code):
    monkeypatch.setenv("TINVEST_TOKEN", "t.fake")
    summary = {"instruments": loaded, "brands": 0, "candles": 0, "errors": ["GONE_TQBR: нет"],
               "seconds": 0}  # fmt: skip
    monkeypatch.setattr(cli.ingest, "run", lambda *a, **kw: summary)
    assert cli.main(["ingest", "--only", "SBER_TQBR"]) == code
    assert "GONE_TQBR: нет" in capsys.readouterr().out


def test_judge_without_laya_is_one_line(monkeypatch, capsys, no_network):
    monkeypatch.setattr(cli.labeler, "laya_installed", lambda: False)
    assert cli.main(["judge", "train"]) == 1
    assert capsys.readouterr().out.strip() == "установите: uv sync --extra ml"


def test_demo_says_when_judge_is_off(capsys, no_network):
    assert cli.main(["demo"]) == 0  # голов в пустой папке теста нет
    assert "вердикт по правилам" in capsys.readouterr().err
