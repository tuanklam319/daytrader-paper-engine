"""FastAPI webhook server. Run:  uvicorn --factory tradeengine.server:create_app --host 127.0.0.1 --port 8787"""
import asyncio
import csv
import hmac
import io
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import ValidationError

from .brokers import build_broker
from .config import ROOT, load_config, load_env_file
from .engine import ET, Engine, iso
from .feed import NullFeed, YahooFeed
from .instruments import INSTRUMENTS
from .journal import Journal
from .models import Alert, PropAccountCreate, PropAccountUpdate
from .news import NewsBlackouts

log = logging.getLogger("tradeengine")
MAX_BODY = 16384
DASHBOARD_HTML = Path(__file__).resolve().parent / "static" / "dashboard.html"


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


def _dashboard_payload(eng: Engine) -> dict:
    start_balance = round(float(eng.cfg["account"]["starting_balance"]), 2)
    op = round(eng.open_pnl(), 2)
    balance = round(float(eng.s["balance"]), 2)
    equity = round(balance + op, 2)
    threshold = round(float(eng.s["threshold"]), 2)
    dd_limit = round(float(eng.risk["trailing_drawdown"]), 2)
    dd_buffer = round(equity - threshold, 2)
    day_realized = round(float(eng.s["day_realized"]), 2)
    daily_pnl = round(day_realized + op, 2)

    all_closed = eng.j.q(
        "SELECT id, exit_ts, net_pnl, fees, r_multiple FROM trades "
        "WHERE status='closed' ORDER BY exit_ts ASC, id ASC"
    )
    total_trades = len(all_closed)
    pnls = [float(t["net_pnl"] or 0.0) for t in all_closed]
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    breakeven = total_trades - wins - losses
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    net_pnl = round(sum(pnls), 2)
    net_pnl_pct = round((net_pnl / start_balance) * 100.0, 2) if start_balance else 0.0
    win_rate = round((wins / total_trades) * 100.0, 1) if total_trades else None
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if total_trades == 0 else None)
    r_vals = [float(t["r_multiple"]) for t in all_closed if t["r_multiple"] is not None]
    avg_r = round(sum(r_vals) / len(r_vals), 2) if r_vals else None
    best_trade = round(max(pnls), 2) if pnls else None
    worst_trade = round(min(pnls), 2) if pnls else None
    total_fees = round(sum(float(t["fees"] or 0.0) for t in all_closed), 2)

    # Equity curve starting from starting_balance
    curve = [{"t": "Start", "balance": start_balance, "pnl": 0.0}]
    running = start_balance
    for t in all_closed:
        p = round(float(t["net_pnl"] or 0.0), 2)
        running = round(running + p, 2)
        curve.append({"t": t["exit_ts"] or "", "balance": running, "pnl": p})

    # Enriched open positions
    open_positions = []
    for p in eng.positions.values():
        d = asdict(p)
        mark_entry = eng.s.get("marks", {}).get(p.symbol)
        mark = float(mark_entry[0]) if mark_entry else float(p.entry_price)
        pv = INSTRUMENTS[p.symbol]["point_value"]
        upnl = round((mark - p.entry_price) * p.direction * p.qty * pv, 2)
        d["mark"] = mark
        d["unrealized_pnl"] = upnl
        d["direction_label"] = "Long" if p.direction > 0 else "Short"
        open_positions.append(d)

    # Most recent 100 closed trades
    recent_trades = eng.j.q(
        "SELECT id, strategy_id, symbol, direction, qty, entry_ts, entry_price, stop, target, "
        "initial_risk_usd, exit_ts, exit_price, exit_reason, gross_pnl, fees, net_pnl, r_multiple, "
        "trading_day, broker FROM trades WHERE status='closed' ORDER BY exit_ts DESC, id DESC LIMIT 100"
    )

    # Most recent 50 signals (sanitized columns only — NEVER includes raw_json or secrets)
    recent_signals = eng.j.q(
        "SELECT id, received_at, strategy_id, symbol, action, qty, entry, stop, target, "
        "trading_day, status, reason FROM signals ORDER BY id DESC LIMIT 50"
    )

    return {
        "now_et": eng.now().astimezone(ET).strftime("%Y-%m-%d %H:%M:%S %Z"),
        "mode": {
            "paper_only": True,
            "broker": eng.broker.name,
            "routes_externally": bool(eng.broker.routes_externally),
            "feed": getattr(eng.feed, "name", "?"),
            "feed_error": getattr(eng.feed, "last_error", None),
        },
        "account": {
            "name": eng.cfg["account"].get("name", "Paper 50K"),
            "balance": balance,
            "start_balance": start_balance,
            "equity": equity,
            "open_pnl": op,
            "hwm": round(float(eng.s["hwm"]), 2),
            "threshold": threshold,
            "dd_limit": dd_limit,
            "dd_buffer": dd_buffer,
            "daily_pnl": daily_pnl,
            "day_realized": day_realized,
            "internal_daily_stop": round(float(eng.risk["internal_daily_stop"]), 2),
            "firm_daily_limit": round(float(eng.risk["daily_loss_limit"]), 2),
            "trades_today": int(eng.s["trades_today"]),
            "max_trades_per_day": int(eng.risk["max_trades_per_day"]),
            "consec_losses": int(eng.s["consec_losses"]),
            "day": eng.s["day"],
            "day_lock": eng.s["day_lock"],
            "killed": bool(eng.s["killed"]),
            "kill_reason": eng.s["kill_reason"],
            "blown": bool(eng.s["blown"]),
            "eval_target": round(start_balance + 3000.0, 2),
        },
        "metrics": {
            "total_trades": total_trades,
            "wins": wins,
            "losses": losses,
            "breakeven": breakeven,
            "win_rate": win_rate,
            "profit_factor": profit_factor,
            "gross_win": round(gross_win, 2),
            "gross_loss": round(gross_loss, 2),
            "net_pnl": net_pnl,
            "net_pnl_pct": net_pnl_pct,
            "avg_r": avg_r,
            "best_trade": best_trade,
            "worst_trade": worst_trade,
            "total_fees": total_fees,
        },
        "equity_curve": curve,
        "open_positions": open_positions,
        "trades": recent_trades,
        "signals": recent_signals,
        "prop_accounts": eng.j.list_prop_accounts(),
    }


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

    @app.get("/", response_class=HTMLResponse)
    async def dashboard():
        if not DASHBOARD_HTML.exists():
            raise HTTPException(500, "dashboard template missing")
        return HTMLResponse(DASHBOARD_HTML.read_text(encoding="utf-8"))

    @app.get("/health")
    async def health():
        return {"ok": True, "broker": eng.broker.name, "paper_only": True}

    @app.get("/api/dashboard")
    async def api_dashboard():
        return _dashboard_payload(eng)

    @app.get("/api/trades.csv")
    async def api_trades_csv():
        rows = eng.j.q(
            "SELECT id, trading_day, strategy_id, symbol, direction, qty, entry_ts, entry_price, "
            "stop, target, initial_risk_usd, exit_ts, exit_price, exit_reason, gross_pnl, fees, "
            "net_pnl, r_multiple, broker FROM trades WHERE status='closed' ORDER BY exit_ts DESC, id DESC"
        )
        cols = [
            "id", "trading_day", "strategy_id", "symbol", "direction", "qty",
            "entry_ts", "entry_price", "stop", "target", "initial_risk_usd",
            "exit_ts", "exit_price", "exit_reason", "gross_pnl", "fees",
            "net_pnl", "r_multiple", "broker",
        ]
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
        return PlainTextResponse(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="daytrader-paper-trades.csv"'},
        )

    @app.post("/api/accounts", status_code=201, dependencies=[Depends(admin)])
    async def create_account(payload: PropAccountCreate):
        acc = eng.j.create_prop_account(payload.model_dump())
        eng._event("prop_account_created", {"id": acc["id"], "firm": acc["firm_name"], "label": acc["account_label"]}, "info")
        return {"ok": True, "account": acc}

    @app.patch("/api/accounts/{account_id}", dependencies=[Depends(admin)])
    async def update_account(account_id: int, payload: PropAccountUpdate):
        updates = payload.model_dump(exclude_unset=True)
        acc = eng.j.update_prop_account(account_id, updates)
        if not acc:
            raise HTTPException(404, "account not found")
        eng._event("prop_account_updated", {"id": account_id, "fields": sorted(updates.keys())}, "info")
        return {"ok": True, "account": acc}

    @app.delete("/api/accounts/{account_id}", dependencies=[Depends(admin)])
    async def delete_account(account_id: int):
        ok = eng.j.delete_prop_account(account_id)
        if not ok:
            raise HTTPException(404, "account not found")
        eng._event("prop_account_deleted", {"id": account_id}, "info")
        return {"ok": True, "deleted_id": account_id}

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
