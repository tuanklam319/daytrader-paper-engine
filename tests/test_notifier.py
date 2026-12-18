"""Outbound paper-trade alert notifier tests (signing, entry/exit/flatten triggers, failure isolation)."""
import hashlib
import hmac
import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.notifier import SIGNATURE_HEADER, TradeAlertNotifier, encode_payload, sign_payload
from test_engine import Rig, bar, et  # noqa: F401

URL = "https://example.invalid/hook"
KEY = "unit-test-signing-key"


class Recorder:
    def __init__(self, fail=None, delay=0.0, status=200):
        self.calls = []
        self.fail = fail
        self.delay = delay
        self.status = status
        self.lock = threading.Lock()

    def __call__(self, url, secret, payload, timeout):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.fail
        with self.lock:
            self.calls.append({"url": url, "secret": secret, "payload": payload, "timeout": timeout})
        return self.status


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.rec = Recorder()
    r.eng.notifier = TradeAlertNotifier(URL, KEY, sender=r.rec)
    r.clock.set_et(2027, 1, 6, 10, 0)
    yield r
    r.client.__exit__(None, None, None)


def events(rig):
    rig.eng.notifier.wait(5)
    return [c["payload"] for c in rig.rec.calls]


# ---------------------------------------------------------------------------------------------
def test_signature_is_stripe_style():
    body = encode_payload({"event_type": "entry", "symbol": "MNQ"})
    hdr = sign_payload(KEY, body, t=1797600000)
    expected = hmac.new(KEY.encode("utf-8"), b"1797600000." + body, hashlib.sha256).hexdigest()
    assert hdr == f"t=1797600000,v1={expected}"
    assert SIGNATURE_HEADER == "X-DayTrader-Signature"
    now = int(time.time())
    t_part = sign_payload(KEY, body).split(",")[0]
    assert abs(int(t_part[2:]) - now) <= 2


def test_post_signed_sends_header_and_exact_body(monkeypatch):
    import tradeengine.notifier as n
    seen = {}

    class Resp:
        status = 202
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout):
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = req.data
        seen["timeout"] = timeout
        return Resp()

    monkeypatch.setattr(n.urllib.request, "urlopen", fake_urlopen)
    payload = {"event_type": "noop", "silent": True}
    assert n.post_signed(URL, KEY, payload) == 202
    assert seen["body"] == encode_payload(payload) and seen["timeout"] == 5.0
    sig = seen["headers"]["x-daytrader-signature"]
    t = int(sig.split(",")[0][2:])
    assert sig == sign_payload(KEY, seen["body"], t=t)


def test_disabled_without_env():
    assert not TradeAlertNotifier.from_env({}).enabled
    assert not TradeAlertNotifier.from_env({"TRADE_ALERT_WEBHOOK_URL": URL}).enabled
    assert TradeAlertNotifier.from_env({"TRADE_ALERT_WEBHOOK_URL": URL, "TRADE_ALERT_WEBHOOK_SECRET": KEY}).enabled
    assert KEY not in repr(TradeAlertNotifier(URL, KEY))


def test_entry_fires_one_alert(rig):
    code, b = rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20990, target=21030, strategy="V3C_OPEN_DRIVE")
    assert b["status"] == "accepted"
    ev = events(rig)
    assert len(ev) == 1
    e = ev[0]
    assert e["event_type"] == "entry" and e["strategy_id"] == "V3C_OPEN_DRIVE" and e["symbol"] == "MNQ"
    assert e["side"] == "LONG" and e["qty"] == 1 and e["entry_price"] == b["fill"]
    assert e["stop_price"] == 20990 and e["target_price"] == 21030
    assert e["risk_usd"] == pytest.approx(abs(b["fill"] - 20990) * 2)
    assert e["paper_balance"] == 50000.0 and e["paper_only"] is True
    assert e["time_et"].startswith("2027-01-06 10:00:00")
    assert rig.rec.calls[0]["timeout"] == 5.0


def test_rejected_entry_fires_nothing(rig):
    _, b = rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=None, target=21030)
    assert b["status"] == "rejected"
    assert events(rig) == []


def test_entry_without_target_has_none(rig):
    _, b = rig.alert("entry_short", "MNQ", qty=1, entry=21000, stop=21010)
    assert b["status"] == "accepted"
    e = events(rig)[0]
    assert e["side"] == "SHORT" and e["target_price"] is None


def test_exit_alert_fires_exit_with_pnl(rig):
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6020)
    rig.clock.set_et(2027, 1, 6, 10, 5)
    _, x = rig.alert("exit", "MES", price=6010)
    assert x["result"] == "closed"
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "exit"]
    x = ev[1]
    t = rig.trade(b["trade_id"])
    assert x["exit_reason"] == "exit_alert" and x["exit_price"] == t["exit_price"]
    assert x["net_pnl"] == t["net_pnl"] and x["r_multiple"] == t["r_multiple"]
    assert x["side"] == "LONG" and x["entry_price"] == b["fill"]
    assert x["day_realized"] == t["net_pnl"] and x["paper_balance"] == pytest.approx(50000 + t["net_pnl"], abs=0.01)
    assert x["paper_only"] is True and x["time_et"].startswith("2027-01-06 10:05:00")


def test_target_hit_on_monitor_fires_exit(rig):
    _, b = rig.alert("entry_long", "MES", qty=2, entry=6000, stop=5995, target=6010)
    rig.feed.set_bars("MES", [bar(et(2027, 1, 6, 10, 1), 6001, 6010.25, 6000, 6010)])
    rig.clock.set_et(2027, 1, 6, 10, 2)
    rig.step()
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "exit"]
    assert ev[1]["exit_reason"] == "target_hit" and ev[1]["net_pnl"] == 95.02


def test_stop_hit_fires_exit(rig):
    rig.alert("entry_short", "MNQ", qty=1, entry=21000, stop=21010, target=20980)
    rig.feed.set_bars("MNQ", [bar(et(2027, 1, 6, 10, 1), 21015, 21020, 21012, 21018)])
    rig.clock.set_et(2027, 1, 6, 10, 2)
    rig.step()
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "exit"] and ev[1]["exit_reason"] == "stop_hit"


def test_flatten_with_position_fires_once(rig):
    rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20990, target=21050, strategy="A6_ONH_ONL_BR")
    rig.clock.set_et(2027, 1, 6, 16, 0)
    _, f = rig.alert("flatten", "MNQ", strategy="A6_ONH_ONL_BR", price=21010)
    assert f["status"] == "accepted"
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "flatten"]
    assert ev[1]["exit_reason"] == "flatten_alert" and ev[1]["strategy_id"] == "A6_ONH_ONL_BR"


def test_empty_flatten_fires_nothing(rig):
    _, f = rig.alert("flatten", "MNQ", strategy="A6_ONH_ONL_BR")
    assert f["status"] == "accepted" and f["results"] == []
    rig.alert("flatten", "ALL")
    rig.client.post("/admin/flatten", headers={"X-Admin-Token": "test-admin"})
    _, x = rig.alert("exit", "MNQ", price=21000)
    assert x["status"] == "ignored"
    assert events(rig) == []


def test_admin_flatten_and_eod_flatten(rig):
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6050)
    rig.clock.set_et(2027, 1, 6, 10, 5)
    rig.client.post("/admin/flatten", headers={"X-Admin-Token": "test-admin"})
    rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20990, target=21050, strategy="S2")
    rig.clock.set_et(2027, 1, 6, 15, 56)
    rig.step()
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "flatten", "entry", "flatten"]
    assert ev[1]["exit_reason"] == "manual_flatten" and ev[3]["exit_reason"] == "flatten_time"


def test_deferred_exit_fires_only_when_closed(rig):
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    rig.clock.set_et(2027, 1, 6, 10, 0, 4)
    _, x = rig.alert("exit", "MES", price=6001)
    assert x["result"] == "deferred"
    assert [e["event_type"] for e in events(rig)] == ["entry"]
    rig.clock.set_et(2027, 1, 6, 10, 0, 10)
    rig.step()
    ev = events(rig)
    assert [e["event_type"] for e in ev] == ["entry", "exit"]
    assert ev[1]["exit_reason"] == "exit_alert(deferred)"


@pytest.mark.parametrize("fail", [TimeoutError("timed out"), ConnectionError("refused"), OSError("dns")])
def test_webhook_errors_do_not_break_trading(rig, fail):
    rig.eng.notifier = TradeAlertNotifier(URL, KEY, sender=Recorder(fail=fail))
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted" and rig.eng.positions
    rig.clock.set_et(2027, 1, 6, 10, 5)
    _, x = rig.alert("exit", "MES", price=6010)
    assert x["result"] == "closed" and not rig.eng.positions
    rig.eng.notifier.wait(5)
    assert rig.eng.notifier.failed == 2


def test_non_2xx_counts_as_failure(rig):
    rig.eng.notifier = TradeAlertNotifier(URL, KEY, sender=Recorder(status=401))
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    rig.eng.notifier.wait(5)
    assert rig.eng.notifier.failed == 1


def test_slow_webhook_does_not_block_execution(rig):
    rig.eng.notifier = TradeAlertNotifier(URL, KEY, sender=Recorder(delay=3.0))
    t0 = time.monotonic()
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    assert time.monotonic() - t0 < 1.5
    rig.eng.notifier.wait(5)


def test_notifier_exception_does_not_break_trading(rig):
    class Broken:
        enabled = True
        def notify(self, payload):
            raise RuntimeError("boom")
    rig.eng.notifier = Broken()
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    rig.clock.set_et(2027, 1, 6, 10, 5)
    _, x = rig.alert("exit", "MES", price=6010)
    assert x["result"] == "closed"
    assert len(rig.events("trade_alert_error")) == 2
