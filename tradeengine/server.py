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
from .journal import seed_tradesyncer, utcnow_iso
from . import prop_rules
from .models import (Alert, PropAccountCreate, PropAccountUpdate, TradovateConnectionSave,
                          TSFollowerCreate, TSFollowerUpdate, TSGroupCreate, TSGroupUpdate,
                          RulesPullRequest, RulesPortalSync, PortalSyncRequest)
from . import tradovate
from .news import NewsBlackouts
from .notifier import TradeAlertNotifier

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
    eng = Engine(cfg, j, broker, feed, news=news, reports_dir=reports, kill_file=kill,
                 notifier=TradeAlertNotifier.from_env())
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
        "prop_accounts": [{**a, "rules": eng.j.get_account_rules(a["id"])} for a in eng.j.list_prop_accounts()],
        "tradovate_connection": tradovate.public_view(eng.j.get_tradovate_connection()),
        "tradesyncer": eng.j.list_ts_groups(),
        "copier": {"default_provider": "builtin_engine", "paper_only": True},
    }


def create_app(engine: Engine | None = None, background: bool | None = None) -> FastAPI:
    eng = engine or build_engine_from_env()
    seed_tradesyncer(eng.j)
    eng.j.get_tradovate_connection()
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
        entry = prop_rules.match_catalog(acc["firm_name"], acc["account_label"], acc["account_size"])
        if entry:
            eng.j.save_account_rules(acc["id"], {**{k: entry[k] for k in (
                "phase", "account_size", "profit_target", "max_drawdown", "drawdown_type", "daily_loss_limit",
                "max_contracts_micro", "max_contracts_mini", "consistency_rule", "min_trading_days",
                "news_trading_rule", "overnight_holding_rule", "automation_copy_rule", "payout_rules",
                "rules_source_url") if entry.get(k) not in (None, "")},
                "catalog_key": entry["key"], "raw_restrictions_notes": entry.get("catalog_notes", ""),
                "sync_status": "catalog_matched", "last_synced_at": utcnow_iso()})
        else:
            eng.j.save_account_rules(acc["id"], {"account_size": acc["account_size"], "sync_status": "not_synced"})
        acc = {**acc, "rules": eng.j.get_account_rules(acc["id"])}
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
        eng.j.delete_account_rules(account_id)
        eng._event("prop_account_deleted", {"id": account_id}, "info")
        return {"ok": True, "deleted_id": account_id}


    # ---------------------------------------------------------------- Tradovate connection module (no order routing)
    @app.get("/api/connections/tradovate")
    async def get_tradovate():
        return tradovate.public_view(eng.j.get_tradovate_connection())

    @app.post("/api/connections/tradovate", dependencies=[Depends(admin)])
    async def save_tradovate(payload: TradovateConnectionSave):
        data = payload.model_dump(exclude_unset=True, exclude_none=True)
        cur = eng.j.get_tradovate_connection()
        changed_conn = any(k in data and data[k] != cur.get(k) for k in ("connection_method", "environment", "username"))
        if changed_conn:
            data.update(status="not_connected", last_test_message="", discovered_accounts=[])
        cfg = eng.j.save_tradovate_connection(data)
        eng._event("tradovate_config_saved", {"fields": sorted(data.keys())}, "info")
        return {"ok": True, "connection": tradovate.public_view(cfg)}

    @app.post("/api/connections/tradovate/test", dependencies=[Depends(admin)])
    async def test_tradovate():
        cfg = eng.j.get_tradovate_connection()
        res = await tradovate.test_connection(cfg)
        from .journal import utcnow_iso
        saved = eng.j.save_tradovate_connection({
            "status": res["status"], "last_tested_at": utcnow_iso(), "last_test_message": res["message"],
            "discovered_accounts": res["accounts"]})
        eng._event("tradovate_connection_test", {"ok": res["ok"], "status": res["status"],
                                                 "environment_used": res["environment_used"]}, "info")
        return {"ok": res["ok"], "message": res["message"], "missing_env": res["missing_env"],
                "environment_used": res["environment_used"], "connection": tradovate.public_view(saved),
                "paper_only": True}

    # ---------------------------------------------------------------- Tradesyncer copy-trading plan (metadata only)
    @app.get("/api/tradesyncer")
    async def get_tradesyncer():
        return {"paper_only": True, "groups": eng.j.list_ts_groups()}

    @app.post("/api/tradesyncer/groups", status_code=201, dependencies=[Depends(admin)])
    async def create_ts_group(payload: TSGroupCreate):
        g = eng.j.create_ts_group(payload.model_dump())
        eng._event("tradesyncer_group_created", {"id": g["id"]}, "info")
        return {"ok": True, "group": g}

    @app.patch("/api/tradesyncer/groups/{group_id}", dependencies=[Depends(admin)])
    async def update_ts_group(group_id: int, payload: TSGroupUpdate):
        g = eng.j.update_ts_group(group_id, payload.model_dump(exclude_unset=True))
        if not g:
            raise HTTPException(404, "group not found")
        return {"ok": True, "group": g}

    @app.delete("/api/tradesyncer/groups/{group_id}", dependencies=[Depends(admin)])
    async def delete_ts_group(group_id: int):
        if not eng.j.delete_ts_group(group_id):
            raise HTTPException(404, "group not found")
        return {"ok": True, "deleted_id": group_id}

    @app.post("/api/tradesyncer/followers", status_code=201, dependencies=[Depends(admin)])
    async def create_ts_follower(payload: TSFollowerCreate):
        if not eng.j.get_ts_group(payload.group_id):
            raise HTTPException(404, "group not found")
        return {"ok": True, "follower": eng.j.create_ts_follower(payload.model_dump())}

    @app.patch("/api/tradesyncer/followers/{follower_id}", dependencies=[Depends(admin)])
    async def update_ts_follower(follower_id: int, payload: TSFollowerUpdate):
        data = payload.model_dump(exclude_unset=True)
        if data.get("group_id") is not None and not eng.j.get_ts_group(data["group_id"]):
            raise HTTPException(404, "group not found")
        f = eng.j.update_ts_follower(follower_id, data)
        if not f:
            raise HTTPException(404, "follower not found")
        return {"ok": True, "follower": f}

    @app.delete("/api/tradesyncer/followers/{follower_id}", dependencies=[Depends(admin)])
    async def delete_ts_follower(follower_id: int):
        if not eng.j.delete_ts_follower(follower_id):
            raise HTTPException(404, "follower not found")
        return {"ok": True, "deleted_id": follower_id}


    # ---------------------------------------------------------------- Multi-account copier alias
    @app.get("/api/copier")
    async def get_copier():
        groups = eng.j.list_ts_groups()
        return {"paper_only": True, "default_provider": "builtin_engine",
                "providers": [
                    {"id": "builtin_engine", "label": "Built-In Engine Copier ($0/mo)", "default": True},
                    {"id": "tradovate_group", "label": "Tradovate Group Trade (Free, Same Login)", "default": False},
                    {"id": "tradesyncer", "label": "Tradesyncer (Optional Paid Copier)", "default": False},
                ],
                "groups": groups}

    # ---------------------------------------------------------------- Prop firm rules & restrictions
    def _rules_view(acc):
        r = eng.j.get_account_rules(acc["id"])
        if r is None:
            r = {"account_id": acc["id"], "sync_status": "not_synced"}
        return r

    @app.get("/api/rules/catalog")
    async def rules_catalog():
        return {"catalog_checked": prop_rules.CATALOG_CHECKED, "plans": prop_rules.catalog_list(),
                "note": "Built-in reference from public rule summaries. Prop firms change rules often - confirm on the firm's rules page or request a portal sync."}

    @app.get("/api/rules/pending-portal-syncs", dependencies=[Depends(admin)])
    async def pending_portal_syncs():
        out = []
        for a in eng.j.list_prop_accounts():
            r = eng.j.get_account_rules(a["id"])
            if r and r["sync_status"] == "portal_sync_requested":
                out.append({"account_id": a["id"], "firm_name": a["firm_name"], "account_label": a["account_label"],
                            "portal_url": r["portal_url"], "account_number": r["portal_account_number"]})
        return {"pending": out}

    @app.post("/api/accounts/{account_id}/pull-rules", dependencies=[Depends(admin)])
    async def pull_rules(account_id: int, payload: RulesPullRequest | None = None):
        payload = payload or RulesPullRequest()
        acc = eng.j.get_prop_account(account_id)
        if not acc:
            raise HTTPException(404, "account not found")
        cur = eng.j.get_account_rules(account_id) or {}
        entry = None
        if payload.catalog_key:
            entry = next((c for c in prop_rules.CATALOG if c["key"] == payload.catalog_key), None)
            if not entry:
                raise HTTPException(422, "unknown catalog_key")
        else:
            entry = prop_rules.match_catalog(acc["firm_name"], acc["account_label"], acc["account_size"])
        upd, msgs = {}, []
        if entry:
            for k in ("phase", "account_size", "profit_target", "max_drawdown", "drawdown_type", "daily_loss_limit",
                      "max_contracts_micro", "max_contracts_mini", "consistency_rule", "min_trading_days",
                      "news_trading_rule", "overnight_holding_rule", "automation_copy_rule", "payout_rules",
                      "rules_source_url"):
                if entry.get(k) not in (None, ""):
                    upd[k] = entry[k]
            upd["catalog_key"] = entry["key"]
            if entry.get("catalog_notes"):
                upd["raw_restrictions_notes"] = entry["catalog_notes"]
            if cur.get("sync_status") != "portal_synced":
                upd["sync_status"] = "catalog_matched"
            msgs.append(f"Matched built-in rulebook: {entry['firm']} {entry['plan']} {int(entry['account_size'] // 1000)}K.")
        else:
            msgs.append("No exact built-in match for this firm/plan. Pick a plan from the catalog or request a portal sync.")
        url = payload.rules_source_url or cur.get("rules_source_url") or (entry or {}).get("rules_source_url") or ""
        if payload.rules_source_url:
            upd["rules_source_url"] = payload.rules_source_url
        web = None
        if payload.fetch_url:
            if not url:
                msgs.append("No public rules URL to fetch.")
            else:
                web = await prop_rules.fetch_public_rules(url)
                msgs.append(web["message"])
                if web["ok"]:
                    if web["snippets"] and cur.get("sync_status") != "portal_synced":
                        upd["sync_status"] = "web_verified"
                    if web["snippets"]:
                        lines = [f"[Public page {web['url']}]"]
                        for topic, hits in web["snippets"].items():
                            lines.append(topic.replace("_", " ") + ": " + " / ".join(hits))
                        base_note = upd.get("raw_restrictions_notes", cur.get("raw_restrictions_notes", "")) or ""
                        upd["raw_restrictions_notes"] = (base_note + "\n" if base_note else "") + "\n".join(lines)
                        upd["raw_restrictions_notes"] = upd["raw_restrictions_notes"][-2000:]
        if upd:
            upd["last_synced_at"] = utcnow_iso()
            eng.j.save_account_rules(account_id, upd)
        eng._event("prop_rules_pulled", {"account_id": account_id, "matched": bool(entry), "web": bool(web and web.get("ok"))}, "info")
        return {"ok": bool(entry) or bool(web and web.get("ok")), "messages": msgs,
                "web_snippets": (web or {}).get("snippets", {}), "rules": eng.j.get_account_rules(account_id),
                "paper_only": True}

    @app.post("/api/accounts/{account_id}/sync-rules", dependencies=[Depends(admin)])
    async def sync_rules(account_id: int, payload: RulesPortalSync):
        if not eng.j.get_prop_account(account_id):
            raise HTTPException(404, "account not found")
        data = payload.model_dump(exclude_unset=True, exclude_none=True)
        data.update(sync_status="portal_synced", last_synced_at=utcnow_iso())
        rules = eng.j.save_account_rules(account_id, data)
        eng._event("prop_rules_portal_synced", {"account_id": account_id, "fields": sorted(data.keys())}, "info")
        return {"ok": True, "rules": rules}

    @app.post("/api/accounts/{account_id}/request-portal-sync", dependencies=[Depends(admin)])
    async def request_portal_sync(account_id: int, payload: PortalSyncRequest | None = None):
        payload = payload or PortalSyncRequest()
        if not eng.j.get_prop_account(account_id):
            raise HTTPException(404, "account not found")
        cur = eng.j.get_account_rules(account_id) or {}
        data = {}
        if payload.portal_url:
            data["portal_url"] = payload.portal_url
        if payload.account_number:
            data["portal_account_number"] = payload.account_number
        if cur.get("sync_status") != "portal_synced":
            data["sync_status"] = "portal_sync_requested"
        rules = eng.j.save_account_rules(account_id, data)
        eng._event("prop_rules_portal_sync_requested", {"account_id": account_id}, "info")
        return {"ok": True, "rules": rules,
                "message": "Portal sync requested. Tell Day Trader in chat to pull your live account rules. "
                           "Logins stay in your private Grok Bot Vault - never stored in this dashboard."}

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
