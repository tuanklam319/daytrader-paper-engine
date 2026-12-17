"""FastAPI webhook server. Run:  uvicorn --factory tradeengine.server:create_app --host 127.0.0.1 --port 8787"""
import asyncio
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .brokers import build_broker
from .config import ROOT, load_config, load_env_file
from .engine import Engine, iso
from .feed import NullFeed, YahooFeed
from .journal import Journal
from .models import Alert
from .news import NewsBlackouts

log = logging.getLogger("tradeengine")
MAX_BODY = 16384


def build_engine_from_env() -> Engine:
    load_env_file()
    cfg = load_config()
    data = Path(os.environ.get("ENGINE_DATA_DIR") or ROOT / "data")
    data.mkdir(parents=True, exist_ok=True)
    j = Journal(os.environ.get("ENGINE_DB") or data / "journal.sqlite")
    broker, notes = build_broker()
    feed = YahooFeed(cfg["sim"]["poll_sec"]) if cfg["sim"]["price_feed"] == "yahoo" else NullFeed()
    news = NewsBlackouts.load(ROOT / cfg["news"]["file"])
    reports = Path(os.environ.get("ENGINE_REPORTS_DIR") or ROOT / "reports" / "daily")
    kill = Path(os.environ.get("ENGINE_KILL_FILE") or ROOT / "run" / "KILL")
    eng = Engine(cfg, j, broker, feed, news=news, reports_dir=reports, kill_file=kill)
    eng.secrets = {"webhook": os.environ.get("WEBHOOK_SECRET", ""), "admin": os.environ.get("ADMIN_TOKEN", "")}
    for n in notes:
        eng._event("broker_config", n, "warn")
    eng._event("engine_start", {"broker": broker.name, "routes_externally": broker.routes_externally}, "info")
    return eng


def create_app(engine: Engine | None = None, background: bool | None = None) -> FastAPI:
    eng = engine or build_engine_from_env()
    run_bg = eng.cfg["server"]["background"] if background is None else background

    @asynccontextmanager
    async def lifespan(app):
        task = None
        if run_bg:
            async def loop():
                while True:
                    try:
                        await eng.scheduler_step()
                    except Exception:
                        log.exception("scheduler_step failed")
                    await asyncio.sleep(eng.cfg["server"]["loop_sec"])
            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()

    app = FastAPI(title="MES/MNQ paper execution engine", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = eng

    def admin(x_admin_token: str = Header(default="")):
        tok = eng.secrets.get("admin", "")
        if not tok or not hmac.compare_digest(x_admin_token, tok):
            raise HTTPException(401, "bad admin token")

    @app.get("/health")
    async def health():
        return {"ok": True, "broker": eng.broker.name, "paper_only": True}

    @app.post("/webhook")
    async def webhook(request: Request):
        body = await request.body()
        ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
        if len(body) > MAX_BODY:
            return JSONResponse({"status": "rejected", "reason": "payload_too_large"}, 413)
        try:
            data = json.loads(body)
            assert isinstance(data, dict)
        except Exception:
            eng._event("bad_payload", {"ip": ip, "body_head": body[:80].decode("utf-8", "replace")})
            return JSONResponse({"status": "rejected", "reason": "invalid_json"}, 400)
        secret = eng.secrets.get("webhook", "")
        if not secret or not hmac.compare_digest(str(data.get("secret", "")), secret):
            eng._event("auth_fail", {"ip": ip, "strategy_id": str(data.get("strategy_id"))[:64]}, "warn")
            return JSONResponse({"status": "rejected", "reason": "unauthorized"}, 401)
        redacted = {k: v for k, v in data.items() if k != "secret"}
        try:
            alert = Alert.model_validate(data)
        except ValidationError as e:
            errs = [{"loc": list(x["loc"]), "msg": x["msg"]} for x in e.errors()]
            eng.j.signal(received_at=iso(eng.now()), strategy_id=str(data.get("strategy_id"))[:64],
                         symbol=str(data.get("symbol"))[:20], action=str(data.get("action"))[:20],
                         trading_day=eng.s["day"], status="rejected", reason="invalid_payload", raw_json=redacted)
            eng._event("signal_rejected", {"reason": "invalid_payload", "errors": errs}, "info")
            return JSONResponse({"status": "rejected", "reason": "invalid_payload", "errors": errs}, 422)
        return await eng.handle_alert(alert, redacted)

    @app.get("/status", dependencies=[Depends(admin)])
    async def status():
        return eng.status_dict()

    @app.post("/admin/kill", dependencies=[Depends(admin)])
    async def kill(reason: str = "manual"):
        return {"ok": True, "closed": await eng.kill(reason)}

    @app.post("/admin/unkill", dependencies=[Depends(admin)])
    async def unkill(force_reset_blown: bool = False):
        return await eng.unkill(force_reset_blown)

    @app.post("/admin/flatten", dependencies=[Depends(admin)])
    async def flatten():
        return {"ok": True, "closed": await eng.flatten_all("manual_flatten")}

    return app
