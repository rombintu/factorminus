import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from factorminus import api, db, judge, labeler, synth
from factorminus.contract import buy_request
from factorminus.engine import Engine, demos

SYNTH_DEMOS = [d for d in demos() if d["set"] == "synth"]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """Сервер в пустой папке: без data/, токена и laya — синтетика и правила."""
    with pytest.MonkeyPatch.context() as mp:
        mp.chdir(tmp_path_factory.mktemp("serve"))
        for name in ("TINVEST_TOKEN", "FM_DB"):
            mp.delenv(name, raising=False)
        mp.setenv("FM_JUDGE_HEADS", "no-heads")  # laya не грузится, даже если установлена
        with TestClient(api.app) as c:
            yield c


def post(client, positions, cash, buy, amount=50_000):
    body = buy_request(positions, cash, buy, amount).model_dump(mode="json")
    return client.post("/v1/verdict", json=body)


def test_health(client):
    body = client.get("/health").json()
    assert body == {"judge": "rules", "worlds": ["synth"], "candles": synth.DATES[-1]}


def test_index_is_html(client):
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "/static/app.js" in r.text
    assert client.get("/static/app.js").status_code == 200


def test_page_is_not_cached(client):
    """После обновления кода браузер не держит старые app.js и style.css."""
    for path in ("/", "/static/app.js", "/static/style.css"):
        assert client.get(path).headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/health").headers


def test_warmup_asks_judge_before_first_request(client, monkeypatch):
    """Прогрев при старте: первый вердикт пользователя не ждёт первого predict."""
    fake, make = judge.FakeJudge("neutral"), api.make_engine
    monkeypatch.setattr(client.app.state, "engine", client.app.state.engine)  # вернуть после

    def with_fake(conn):
        engine = make(conn)
        engine.judge = fake
        return engine

    monkeypatch.setattr(api, "make_engine", with_fake)
    with TestClient(api.app):
        assert len(fake.texts) == 1


def test_demo_lists_synth_portfolios(client):
    body = client.get("/v1/demo").json()
    assert [d["name"] for d in body["demos"]] == [d["name"] for d in SYNTH_DEMOS]
    assert set(body["demos"][0]) == {"name", "set", "portfolio", "cash", "steps"}
    assert body["factors"]["oil_gas"] == "нефть и газ"


def test_index_purchase_is_400(client):
    r = post(client, {"SYN_IDXA": 100_000}, 0, "SYN_MARKET")
    assert r.status_code == 400 and "индекс" in r.json()["error"]


def test_unknown_portfolio_paper_is_400(client):
    r = post(client, {"SYN_NOPE": 100_000}, 0, "SYN_OIL1")
    assert r.status_code == 400 and "SYN_NOPE" in r.json()["error"]


def test_bad_json_is_422(client):
    r = client.post("/v1/verdict", content="{не json", headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert client.post("/v1/verdict", json={"operation": "buy"}).status_code == 422


def test_api_matches_engine_on_every_demo_step(client):
    """Один источник истины: ответ API на шагах демо совпадает с engine.verdict."""
    conn = db.connect(":memory:")
    labeler.write_synth(conn)
    engine = Engine(conn, mcp=synth.OfflineMcp(), worlds=(True,))
    steps = 0
    for d in SYNTH_DEMOS:
        pos, cash = dict(d["portfolio"]), d["cash"]
        for buy, amount in d["steps"]:
            r = post(client, pos, cash, buy, amount)
            want = engine.verdict(buy_request(pos, cash, buy, amount))
            got = r.json()
            assert r.status_code == 200
            assert (got["verdict"], got["headline"], got["facts"]) == (
                want.verdict,
                want.headline,
                want.facts,
            )
            pos[buy] = pos.get(buy, 0) + amount
            cash = max(0, cash - amount)
            steps += 1
    assert steps == sum(len(d["steps"]) for d in SYNTH_DEMOS) > 0


class Agent:
    """Заглушка laya.Agent: падает по просьбе и ловит predict в двух потоках сразу."""

    def __init__(self, fail=False):
        self.fail, self.busy = fail, threading.Lock()

    def predict(self, text, questions):
        if self.fail:
            raise RuntimeError("laya упала")
        assert self.busy.acquire(blocking=False), "predict в двух потоках сразу"
        time.sleep(0.01)
        self.busy.release()
        return {"answers": {"verdict": {"choice": "neutral", "route": "auto"}}}


def test_laya_predict_is_serialized():
    j = judge.LayaJudge()
    j.agent = Agent()
    with ThreadPoolExecutor(4) as pool:
        assert {r.verdict for r in pool.map(j.judge, ["текст"] * 8)} == {"neutral"}


def test_laya_failure_falls_back_to_rules(client):
    j = judge.LayaJudge()
    j.agent = Agent(fail=True)
    engine = client.app.state.engine
    engine.judge = j
    try:
        r = post(client, {"SYN_IDXA": 900_000}, 100_000, "SYN_IDXB")
        assert r.status_code == 200 and r.json()["trace"]["echelon"] == "rules"
        assert client.get("/health").json()["judge"] == "rules"
    finally:
        engine.judge = None
