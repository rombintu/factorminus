"""HTTP API и страница показа: тонкая обёртка над Engine, ответы по контракту 1.1."""

import contextlib
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, labeler, rules
from .contract import VerdictRequest, VerdictResponse
from .engine import demos, make_engine

STATIC = Path(__file__).with_name("static")
WORLDS = {True: "synth", False: "real"}
DEMO_KEYS = ("name", "set", "portfolio", "cash", "steps")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Движок создаётся один раз: синтетика пишется в базу, реальные бумаги — если они есть."""
    with contextlib.closing(db.connect(config.db_path())) as conn:
        labeler.write_synth(conn)
        app.state.engine = make_engine(conn)
    yield
    app.state.engine.close()


app = FastAPI(title="Фактор-минус", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.exception_handler(ValueError)
async def bad_request(request: Request, e: ValueError) -> JSONResponse:
    """Покупка индекса или бумаги портфеля нет в базе."""
    return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/v1/verdict")
def verdict(req: VerdictRequest, request: Request) -> VerdictResponse:
    return request.app.state.engine.verdict(req)


@app.get("/v1/demo")
def demo(request: Request) -> dict:
    """Демо-портфели загруженных миров и названия факторов для полос долей."""
    loaded = {WORLDS[flag] for flag in request.app.state.engine.worlds}
    shown = [{k: d[k] for k in DEMO_KEYS} for d in demos() if d["set"] in loaded]
    return {"demos": shown, "factors": rules.FACTORS | {"cash": "деньги"}}


@app.get("/health")
def health(request: Request) -> dict:
    engine = request.app.state.engine
    laya = engine.judge is not None and not engine.judge.failed
    return {
        "judge": "laya" if laya else "rules",
        "worlds": [WORLDS[flag] for flag in engine.worlds],
        "candles": max(w.m.dates[-1] for w in engine.worlds.values()),
    }


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")
