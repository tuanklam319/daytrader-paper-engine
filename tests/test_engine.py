"""End-to-end tests: HTTP webhook -> engine -> SimBroker (and bridge adapters with a mock transport), fake clock + feed."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.brokers import SimBroker, build_broker, CrossTradeBroker, PickMyTradeBroker
from tradeengine.config import ROOT, load_config
from tradeengine.engine import Engine
from tradeengine.feed import Bar, StaticFeed
from tradeengine.journal import Journal
from tradeengine.news import NewsBlackouts
from tradeengine.reporting import full_report, write_daily_summary

ET = ZoneInfo("America/New_York")
SECRET, ADMIN = "test-secret", "test-admin"


class Clock:
    def __init__(self, dt):
        self.t = dt

    def __call__(self):
        return self.t

    def set_et(self, y, mo, d, h, mi, s=0):
        self.t = datetime(y, mo, d, h, mi, s, tzinfo=ET).astimezone(timezone.utc)

    def add(self, **kw):
        self.t += timedelta(**kw)


def et(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=ET).astimezone(timezone.utc)


class Rig:
    def __init__(self, tmp, overrides=None, broker=None):
        self.cfg = load_config(ROOT / "config" / "engine.toml", overrides or {})
        self.cfg["server"]["background"] = False
        self.clock = Clock(et(2027, 1, 6, 9, 0))      # Wednesday, no scheduled news
        self.feed = StaticFeed()
        self.j = Journal(tmp / "j.sqlite")
        self.kill_file = tmp / "KILL"
        self.eng = Engine(self.cfg, self.j, broker or SimBroker(), self.feed, clock=self.clock,
                          news=NewsBlackouts.load(ROOT / "config" / "news_blackouts.toml"),
                          reports_dir=tmp / "reports", kill_file=self.kill_file)
        self.eng.secrets = {"webhook": SECRET, "admin": ADMIN}
        from tradeengine.server import create_app
        self.client = TestClient(create_app(self.eng, background=False))
        self.client.__enter__()

    def alert(self, action, symbol="MES", qty=1, entry=None, stop=None, target=None, strategy="S1_ORB", **kw):
        p = {"secret": SECRET, "strategy_id": strategy, "symbol": symbol, "action": action, "qty": qty,
             "entry": entry, "stop": stop, "target": target,
             "timestamp": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"), **kw}
        r = self.client.post("/webhook", json={k: v for k, v in p.items() if v is not None})
        return r.status_code, r.json()

    def step(self):
        self.client.portal.call(self.eng.scheduler_step)

    def events(self, type_):
        return self.j.q("SELECT * FROM risk_events WHERE type=?", (type_,))

    def trade(self, tid):
        return self.j.q("SELECT * FROM trades WHERE id=?", (tid,))[0]


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.client.__exit__(None, None, None)


def bar(dt, o, h, l, c):
    return Bar(dt, o, h, l, c)


# ---------------------------------------------------------------------------------------------
def test_auth_and_validation(rig):
    r = rig.client.post("/webhook", json={"secret": "wrong", "strategy_id": "X", "symbol": "MES", "action": "entry_long"})
    assert r.status_code == 401
    assert rig.events("auth_fail")
    r = rig.client.post("/webhook", content=b"not json")
    assert r.status_code == 400
    code, body = rig.alert("buy_now")
    assert code == 422 and body["reason"] == "invalid_payload"
    code, body = rig.alert("entry_long", symbol="ES")
    assert body["reason"] == "unknown_symbol"


def test_entry_bracket_target_hit_journal(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    code, b = rig.alert("entry_long", "MES1!", qty=2, entry=6000, stop=5995, target=6010)
    assert code == 200 and b["status"] == "accepted" and b["qty"] == 2 and b["fill"] == 6000.25
    rig.feed.set_bars("MES", [bar(et(2027, 1, 6, 9, 59), 5990, 6020, 5980, 6000),   # pre-entry bar: ignored
                              bar(et(2027, 1, 6, 10, 1), 6001, 6010.25, 6000, 6010)])
    rig.clock.set_et(2027, 1, 6, 10, 2)
    rig.step()
    t = rig.trade(b["trade_id"])
    assert t["status"] == "closed" and t["exit_reason"] == "target_hit" and t["exit_price"] == 6010
    # (6010 - 6000.25) * 2 contracts * $5 = 97.50 gross ; fees 4 sides * 0.62 = 2.48
    assert t["gross_pnl"] == 97.5 and t["fees"] == 2.48 and t["net_pnl"] == 95.02
    assert abs(t["r_multiple"] - 95.02 / 52.5) < 0.01
    assert len(rig.j.q("SELECT * FROM fills WHERE trade_id=?", (b["trade_id"],))) == 2
    assert rig.j.q("SELECT status FROM signals")[0]["status"] == "accepted"
    assert rig.eng.s["balance"] == pytest.approx(50095.02)


def test_stop_gap_fill_short(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_short", "MNQ", qty=1, entry=21000, stop=21010, target=20980)
    assert b["fill"] == 20999.75
    rig.feed.set_bars("MNQ", [bar(et(2027, 1, 6, 10, 1), 21015, 21020, 21012, 21018)])   # gaps over stop
    rig.clock.set_et(2027, 1, 6, 10, 2); rig.step()
    t = rig.trade(b["trade_id"])
    assert t["exit_reason"] == "stop_hit" and t["exit_price"] == 21015.25   # open + 1 tick, not the stop
    assert t["net_pnl"] == round((20999.75 - 21015.25) * 2 - 1.24, 2)


def test_size_caps_and_correlated_hedge(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=10, entry=6000, stop=5998, target=6010)
    assert b["qty"] == 5                                     # max_contracts MES = 5
    assert rig.events("size_reduced")
    _, b2 = rig.alert("entry_short", "MNQ", qty=1, entry=21000, stop=21010, target=20980, strategy="S2_VWAP")
    assert b2["reason"] == "correlated_hedge_blocked"
    _, b3 = rig.alert("entry_long", "MNQ", qty=2, entry=21000, stop=20990, target=21030, strategy="S3_TP")
    assert b3["reason"] == "risk_size_zero" and b3["binding"] == "max_total_mes_equiv"   # 5 MES already = 5.0 equiv


def test_risk_budget_sizing(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    # per contract: (|21000.25-20900| + 0.25) * $2 + 1.24 = 202.24 -> $250 cap allows 1
    _, b = rig.alert("entry_long", "MNQ", qty=2, entry=21000, stop=20900, target=21200)
    assert b["qty"] == 1
    ev = json.loads(rig.events("size_reduced")[0]["detail"])
    assert ev["binding"] == "risk_budget"


def test_internal_daily_stop_lockout_realized(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=4, entry=6000, stop=5990, target=6020)
    assert b["qty"] == 4
    rig.feed.set_bars("MES", [bar(et(2027, 1, 6, 10, 1), 5970, 5972, 5960, 5965)])   # gap through stop
    rig.clock.set_et(2027, 1, 6, 10, 2); rig.step()
    t = rig.trade(b["trade_id"])
    assert t["exit_price"] == 5969.75 and t["net_pnl"] < -600
    assert rig.eng.s["day_lock"] == "internal_daily_stop"
    _, b2 = rig.alert("entry_long", "MES", qty=1, entry=5970, stop=5965, target=5980)
    assert b2["reason"] == "day_locked"
    # next trading day unlocks
    rig.clock.set_et(2027, 1, 7, 9, 45); rig.step()
    assert rig.eng.s["day_lock"] is None
    _, b3 = rig.alert("entry_long", "MES", qty=1, entry=5970, stop=5965, target=5980)
    assert b3["status"] == "accepted"


def test_open_pnl_daily_lockout_and_flatten(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=4, entry=6000, stop=5980, target=6040)
    assert b["status"] == "accepted" and b["qty"] == 2
    rig.clock.set_et(2027, 1, 6, 10, 0, 30)
    rig.feed.set_last("MES", 5935.0, rig.clock())          # risk cap sized to 2 lots; open P&L = -652.50 - 2.48 fees
    rig.step()
    assert rig.eng.s["day_lock"] == "internal_daily_stop"
    t = rig.trade(b["trade_id"])
    assert t["status"] == "closed" and t["exit_reason"] == "internal_daily_stop" and t["exit_price"] == 5934.75


def test_max_consecutive_losses(rig):
    for i in range(3):
        rig.clock.set_et(2027, 1, 6, 10, 10 * i)
        _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5998, target=6004)
        assert b["status"] == "accepted", b
        rig.clock.add(minutes=1)
        _, x = rig.alert("exit", "MES", price=5999)
        assert x["result"] == "closed"
    assert rig.eng.s["day_lock"] == "max_consecutive_losses"
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5998, target=6004)
    assert b["reason"] == "day_locked"


def test_flatten_time_and_entry_window(rig):
    rig.clock.set_et(2027, 1, 6, 15, 40)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6050)
    assert b["status"] == "accepted"
    rig.clock.set_et(2027, 1, 6, 15, 46)
    _, b2 = rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20990, target=21050, strategy="S2")
    assert b2["reason"] == "outside_entry_window"
    rig.clock.set_et(2027, 1, 6, 15, 54, 59); rig.feed.set_last("MES", 6003.0, rig.clock()); rig.step()
    assert rig.eng.positions
    rig.clock.set_et(2027, 1, 6, 15, 55, 0); rig.step()
    assert not rig.eng.positions
    t = rig.trade(b["trade_id"])
    assert t["exit_reason"] == "flatten_time" and t["exit_price"] == 6002.75
    rig.clock.set_et(2027, 1, 6, 16, 6); rig.step()          # daily summary written after 16:05
    assert (rig.eng.reports_dir / "2027-01-06.md").exists()


def test_min_hold_defers_exit(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0, 0)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    rig.clock.set_et(2027, 1, 6, 10, 0, 4)
    _, x = rig.alert("exit", "MES", price=6001)
    assert x["result"] == "deferred"
    rig.clock.set_et(2027, 1, 6, 10, 0, 8); rig.step()
    assert rig.eng.positions
    rig.clock.set_et(2027, 1, 6, 10, 0, 10); rig.step()
    t = rig.trade(b["trade_id"])
    assert t["status"] == "closed" and t["exit_reason"] == "exit_alert(deferred)" and t["exit_price"] == 6000.75
    assert rig.events("min_hold_deferred")


def test_news_blackout(rig):
    rig.clock.set_et(2027, 1, 27, 14, 0)    # FOMC statement day
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["reason"] == "news_blackout" and "FOMC" in b["window"]


def test_trailing_drawdown_eod_then_breach(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=5, entry=6000, stop=5995, target=6020)
    rig.clock.add(minutes=5)
    rig.alert("exit", "MES", price=6020)                  # ~ +490
    assert rig.eng.s["hwm"] == 50000                       # EOD mode: HWM unchanged intraday
    rig.clock.set_et(2027, 1, 7, 9, 0); rig.step()        # rollover
    assert rig.eng.s["hwm"] > 50400 and rig.eng.s["threshold"] == pytest.approx(rig.eng.s["hwm"] - 2000)
    # breach intraday through open P&L (gap far beyond stop, no bar yet)
    rig.clock.set_et(2027, 1, 7, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=5, entry=6000, stop=5995, target=6020)
    assert b["status"] == "accepted"
    rig.clock.add(seconds=30); rig.feed.set_last("MES", 5900.0, rig.clock()); rig.step()
    s = rig.eng.s
    assert s["blown"] and s["killed"] and s["kill_reason"] == "trailing_drawdown_breach"
    assert rig.events("trailing_drawdown_breach") and not rig.eng.positions
    _, b = rig.alert("entry_long", "MES", qty=1, entry=5900, stop=5895, target=5920)
    assert b["reason"] == "account_blown_trailing_drawdown"


def test_kill_switch_api_and_file(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert rig.client.post("/admin/kill").status_code == 401
    rig.clock.add(seconds=20); rig.feed.set_last("MES", 6001.0, rig.clock())
    r = rig.client.post("/admin/kill", headers={"X-Admin-Token": ADMIN}, params={"reason": "test"})
    assert r.status_code == 200 and not rig.eng.positions
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["reason"] == "kill_switch_active"
    assert rig.client.post("/admin/unkill", headers={"X-Admin-Token": ADMIN}).json()["ok"]
    rig.clock.add(seconds=1)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    rig.kill_file.write_text("x"); rig.clock.add(seconds=20); rig.step()
    assert rig.eng.s["killed"] and not rig.eng.positions
    assert not rig.client.post("/admin/unkill", headers={"X-Admin-Token": ADMIN}).json()["ok"]  # file still there
    st = rig.client.get("/status", headers={"X-Admin-Token": ADMIN}).json()
    assert st["account"]["killed"]


def test_duplicate_stale_and_ownership(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010, alert_id="abc")
    _, d = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010, alert_id="abc")
    assert d["reason"] == "duplicate"
    old = (rig.clock() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _, s = rig.alert("exit", "MES", timestamp=old)
    assert s["reason"] == "stale_alert"
    rig.clock.add(minutes=1)
    _, o = rig.alert("exit", "MES", strategy="OTHER", price=6002)
    assert o["reason"] == "position_owned_by_other_strategy"
    _, x = rig.alert("exit", "MES", price=6002)
    assert x["result"] == "closed" and x["exit"] == 6001.75
    _, y = rig.alert("exit", "MES", price=6002, alert_id="later")
    assert y["status"] == "ignored"


def test_reverse_same_strategy(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    rig.clock.add(minutes=2)
    _, b = rig.alert("entry_short", "MES", qty=1, entry=6004, stop=6009, target=5994)
    assert b["status"] == "accepted" and rig.eng.positions[("S1_ORB", "MES")].direction == -1
    assert rig.j.q("SELECT exit_reason FROM trades WHERE id=1")[0]["exit_reason"] == "reverse"


def test_max_trades_per_day(tmp_path):
    r = Rig(tmp_path, {"risk": {"max_trades_per_day": 2, "max_consecutive_losses": 99}})
    for i in range(2):
        r.clock.set_et(2027, 1, 6, 10, 10 * i)
        _, b = r.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
        r.clock.add(minutes=1); r.alert("exit", "MES", price=6001)
    r.clock.set_et(2027, 1, 6, 11, 0)
    _, b = r.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["reason"] == "max_trades_per_day"


def test_crosstrade_adapter_payloads(tmp_path):
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, text="ok")
    xt = CrossTradeBroker("https://app.crosstrade.io/v1/send/uid/chan", "XTKEY", "DEMO123", transport=httpx.MockTransport(handler))
    r = Rig(tmp_path, broker=xt)
    r.clock.set_et(2027, 1, 6, 10, 0)
    _, b = r.alert("entry_long", "MES", qty=2, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted" and b["broker"] == "crosstrade"
    assert seen[0] == {"key": "XTKEY", "command": "place", "account": "DEMO123", "instrument": "MES1!", "action": "buy",
                       "qty": 2, "order_type": "market", "tif": "day", "destination": "tradovate",
                       "take_profit": "6010.00", "stop_loss": "5995.00"}
    r.clock.add(minutes=1)
    r.alert("exit", "MES", price=6003)
    assert seen[1] == {"key": "XTKEY", "command": "closeposition", "account": "DEMO123", "instrument": "MES1!", "destination": "tradovate"}
    assert all(p["key"] == "***" for p in xt.sent)    # journal/status only see redacted copies


def test_bridge_error_rejects_entry(tmp_path):
    xt = CrossTradeBroker("https://x/y", "K", "DEMO1", transport=httpx.MockTransport(lambda req: httpx.Response(500, text="boom")))
    r = Rig(tmp_path, broker=xt)
    r.clock.set_et(2027, 1, 6, 10, 0)
    _, b = r.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["reason"] == "broker_error" and not r.eng.positions


def test_pickmytrade_payload():
    import asyncio
    from tradeengine.brokers import BracketOrder
    seen = []
    pmt = PickMyTradeBroker("https://api.pickmytrade.trade/v2/add-trade-data", "TOK", "ACC1",
                            transport=httpx.MockTransport(lambda req: (seen.append(json.loads(req.content)), httpx.Response(200))[1]))
    asyncio.run(pmt.place_bracket(BracketOrder("MNQ", "sell", 1, 21000, 21010, 20980, "S", "c1")))
    p = seen[0]
    assert (p["symbol"], p["data"], p["quantity"], p["sl"], p["tp"], p["token"], p["account_id"]) == ("MNQ", "sell", 1, 21010, 20980, "TOK", "ACC1")


def test_build_broker_safety():
    b, notes = build_broker({"BROKER": "crosstrade", "XT_WEBHOOK_URL": "u", "XT_SECRET_KEY": "k", "XT_ACCOUNT": "A"})
    assert b.name == "sim" and "ENGINE_PAPER_ACK" in notes[0]
    env = {"BROKER": "crosstrade", "XT_WEBHOOK_URL": "u", "XT_SECRET_KEY": "k", "XT_ACCOUNT": "A",
           "ENGINE_PAPER_ACK": "I_CONFIRM_EVAL_OR_DEMO_ACCOUNT", "PAPER_ACCOUNT_ALLOWLIST": "B"}
    assert build_broker(env)[0].name == "sim"
    env["PAPER_ACCOUNT_ALLOWLIST"] = "A"
    assert build_broker(env)[0].name == "crosstrade"
    assert build_broker({})[0].name == "sim"


def test_metrics_and_daily_summary(rig, tmp_path):
    prices = [(6010, "win"), (5998, "loss"), (6006, "win")]
    for i, (px, _) in enumerate(prices):
        rig.clock.set_et(2027, 1, 6, 10 + i, 0)
        rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6020)
        rig.clock.add(minutes=3)
        rig.alert("exit", "MES", price=px)
    rep = full_report(rig.j)
    o = rep["overall"]
    assert o["trades"] == 3 and o["wins"] == 2 and o["losses"] == 1
    # nets: (6009.75-6000.25)*5-1.24=46.26 ; (5997.75-6000.25)*5-1.24=-13.74 ; (6005.75-6000.25)*5-1.24=26.26
    assert o["net_pnl"] == pytest.approx(58.78) and o["profit_factor"] == pytest.approx(round(72.52 / 13.74, 2))
    assert set(rep["by_time_of_day_et"]) == {"10:00", "11:00", "12:00"}
    p = write_daily_summary(rig.j, "2027-01-06", tmp_path / "rep")
    assert "Net P&L: 58.78" in p.read_text()


def test_legacy_pine_payload(rig):
    """The JSON format already emitted by pine/s1_orb.pine (plus the required secret)."""
    rig.clock.set_et(2027, 1, 6, 10, 0)
    p = {"secret": SECRET, "strategy_id": "S1_ORB", "event": "entry", "symbol": "MESH2027", "side": "sell", "qty": 1,
         "price": 6000.0, "stop": 6006.0, "target": 5988.0, "account_mode": "eval", "reason": "orb_break",
         "bar_time": "2027-01-06T09:55:00-0500", "mode": "paper"}
    b = rig.client.post("/webhook", json=p).json()
    assert b["status"] == "accepted" and rig.eng.positions[("S1_ORB", "MES")].direction == -1
    rig.clock.add(minutes=1)
    x = rig.client.post("/webhook", json={**p, "event": "exit", "side": "buy", "price": 5995.0, "stop": None, "target": None,
                                          "reason": "bracket_or_forced"}).json()
    assert x["result"] == "closed" and x["exit"] == 5995.25
