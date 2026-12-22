"""Telegram paper-signal delivery tests (formatting, skip when unconfigured, triggers, failure isolation)."""
import logging
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.notifier import TradeAlertNotifier, format_telegram_message
from test_engine import Rig, bar, et  # noqa: F401
from test_notifier import Recorder, URL, KEY

TG_TOKEN = "000000:unit-test-telegram-token"
TG_CHAT = "-1001234567890"

ENTRY = {"event_type": "entry", "strategy_id": "V3C_OPEN_DRIVE", "symbol": "MNQ", "side": "LONG", "qty": 1,
         "entry_price": 28271.25, "stop_price": 28205.0, "target_price": 28400.5,
         "time_et": "2026-12-22 09:45:00 EST"}
EXIT = {"event_type": "exit", "strategy_id": "V3C_OPEN_DRIVE", "symbol": "MNQ", "side": "LONG", "qty": 1,
        "entry_price": 28271.25, "exit_price": 28400.5, "exit_reason": "target_hit", "net_pnl": 257.03,
        "paper_balance": 50257.03, "time_et": "2026-12-22 10:30:00 EST"}


class TgRecorder:
    def __init__(self, fail=None, delay=0.0, status=200):
        self.calls = []
        self.fail = fail
        self.delay = delay
        self.status = status
        self.lock = threading.Lock()

    def __call__(self, token, chat_id, text, timeout):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.fail
        with self.lock:
            self.calls.append({"token": token, "chat_id": chat_id, "text": text, "timeout": timeout})
        return self.status


def tg_texts(n, rec):
    n.wait(5)
    return [c["text"] for c in rec.calls]


# ------------------------------------------------------------------ formatting
def test_format_entry_message():
    msg = format_telegram_message(ENTRY)
    assert msg.splitlines() == [
        "[PAPER] ENTRY — LONG MNQ (1 ct)",
        "Strategy: V3C_OPEN_DRIVE",
        "Entry: 28,271.25",
        "Stop: 28,205.00",
        "Target: 28,400.50",
        "Time: 2026-12-22 09:45:00 EST",
    ]


def test_format_short_entry_without_target_omits_target():
    p = dict(ENTRY, side="SHORT", target_price=None)
    msg = format_telegram_message(p)
    assert msg.startswith("[PAPER] ENTRY — SHORT MNQ (1 ct)")
    assert "Target" not in msg and "Stop: 28,205.00" in msg


def test_format_exit_message_positive_pnl():
    msg = format_telegram_message(EXIT)
    lines = msg.splitlines()
    assert lines[0] == "[PAPER] EXIT — MNQ (1 ct)"
    assert "Strategy: V3C_OPEN_DRIVE" in lines
    assert "Exit: 28,400.50" in lines
    assert "P&L: +$257.03" in lines
    assert "Balance: $50,257.03" in lines
    assert lines[-1] == "Time: 2026-12-22 10:30:00 EST"


def test_format_exit_negative_pnl_and_flatten():
    msg = format_telegram_message(dict(EXIT, net_pnl=-66.47, paper_balance=49933.53))
    assert "P&L: -$66.47" in msg and "Balance: $49,933.53" in msg
    fl = format_telegram_message(dict(EXIT, event_type="flatten", exit_reason="flatten_time"))
    assert fl.startswith("[PAPER] EXIT — MNQ (1 ct)") and "flatten_time (flatten)" in fl


# ------------------------------------------------------------------ configuration
def test_telegram_skipped_when_unconfigured():
    assert not TradeAlertNotifier.from_env({}).telegram_enabled
    assert not TradeAlertNotifier.from_env({"TELEGRAM_BOT_TOKEN": TG_TOKEN}).telegram_enabled
    assert not TradeAlertNotifier.from_env({"TELEGRAM_CHAT_ID": TG_CHAT}).telegram_enabled
    assert not TradeAlertNotifier.from_env({"TELEGRAM_BOT_TOKEN": "  ", "TELEGRAM_CHAT_ID": TG_CHAT}).telegram_enabled
    n = TradeAlertNotifier.from_env({"TELEGRAM_BOT_TOKEN": TG_TOKEN})
    rec = TgRecorder()
    n._tg_sender = rec
    # webhook-only or nothing configured: notify never calls Telegram
    n.telegram_chat_id = ""
    n._deliver_telegram  # attribute exists
    assert tg_texts(n, rec) == []


def test_from_env_reads_telegram_vars_and_repr_hides_token():
    n = TradeAlertNotifier.from_env({"TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": TG_CHAT})
    assert n.telegram_enabled and n.enabled and not n.webhook_enabled
    assert TG_TOKEN not in repr(n)
    both = TradeAlertNotifier.from_env({"TRADE_ALERT_WEBHOOK_URL": URL, "TRADE_ALERT_WEBHOOK_SECRET": KEY,
                                        "TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": TG_CHAT})
    assert both.webhook_enabled and both.telegram_enabled


def test_post_telegram_targets_sendmessage(monkeypatch):
    import tradeengine.notifier as m
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout):
        seen["url"] = req.full_url
        seen["body"] = req.data
        seen["timeout"] = timeout
        return Resp()

    monkeypatch.setattr(m.urllib.request, "urlopen", fake_urlopen)
    assert m.post_telegram(TG_TOKEN, TG_CHAT, "hi", 5.0) == 200
    import json
    assert seen["url"] == f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    assert json.loads(seen["body"])["chat_id"] == TG_CHAT and json.loads(seen["body"])["text"] == "hi"
    assert seen["timeout"] == 5.0


# ------------------------------------------------------------------ engine triggers
@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.rec = Recorder()
    r.tg = TgRecorder()
    r.eng.notifier = TradeAlertNotifier(URL, KEY, sender=r.rec, telegram_token=TG_TOKEN,
                                        telegram_chat_id=TG_CHAT, telegram_sender=r.tg)
    r.clock.set_et(2027, 1, 6, 10, 0)
    yield r
    r.client.__exit__(None, None, None)


def test_entry_and_exit_send_telegram_and_webhook(rig):
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    rig.clock.set_et(2027, 1, 6, 10, 5)
    _, x = rig.alert("exit", "MES", price=6010)
    assert x["result"] == "closed"
    rig.eng.notifier.wait(5)
    texts = [c["text"] for c in rig.tg.calls]
    assert len(texts) == 2
    assert texts[0].startswith("[PAPER] ENTRY — LONG MES (1 ct)")
    assert "Stop: 5,995.00" in texts[0] and "Target: 6,010.00" in texts[0]
    assert texts[1].startswith("[PAPER] EXIT — MES (1 ct)") and "P&L: +$" in texts[1] and "Balance: $" in texts[1]
    assert all(c["chat_id"] == TG_CHAT for c in rig.tg.calls)
    assert [c["payload"]["event_type"] for c in rig.rec.calls] == ["entry", "exit"]


def test_flatten_with_position_sends_telegram_exit(rig):
    rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20990, target=21050, strategy="A6_ONH_ONL_BR")
    rig.clock.set_et(2027, 1, 6, 16, 0)
    rig.alert("flatten", "MNQ", strategy="A6_ONH_ONL_BR", price=21010)
    texts = tg_texts(rig.eng.notifier, rig.tg)
    assert len(texts) == 2 and texts[1].startswith("[PAPER] EXIT — MNQ (1 ct)")
    assert "Strategy: A6_ONH_ONL_BR" in texts[1]


def test_zero_position_flatten_stays_silent_on_telegram(rig):
    rig.alert("flatten", "MNQ", strategy="A6_ONH_ONL_BR")
    rig.alert("flatten", "ALL")
    rig.client.post("/admin/flatten", headers={"X-Admin-Token": "test-admin"})
    _, x = rig.alert("exit", "MNQ", price=21000)
    assert x["status"] == "ignored"
    assert tg_texts(rig.eng.notifier, rig.tg) == []
    assert rig.rec.calls == []


def test_rejected_entry_sends_no_telegram(rig):
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=6010, target=6020)  # stop above entry -> reject
    assert b["status"] != "accepted"
    assert tg_texts(rig.eng.notifier, rig.tg) == []


def test_telegram_only_configuration_still_alerts(rig):
    rig.eng.notifier = TradeAlertNotifier(telegram_token=TG_TOKEN, telegram_chat_id=TG_CHAT, telegram_sender=rig.tg)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    assert len(tg_texts(rig.eng.notifier, rig.tg)) == 1


def test_unconfigured_telegram_never_called(rig):
    rig.tg2 = TgRecorder()
    rig.eng.notifier = TradeAlertNotifier(URL, KEY, sender=rig.rec, telegram_sender=rig.tg2)
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    rig.eng.notifier.wait(5)
    assert rig.tg2.calls == [] and len(rig.rec.calls) == 1


# ------------------------------------------------------------------ failure isolation
@pytest.mark.parametrize("fail", [TimeoutError("timed out"), ConnectionError("refused"), OSError("dns")])
def test_telegram_errors_do_not_break_trading_or_webhook(rig, fail, caplog):
    rig.tg.fail = fail
    with caplog.at_level(logging.WARNING):
        _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
        assert b["status"] == "accepted"
        rig.clock.set_et(2027, 1, 6, 10, 5)
        _, x = rig.alert("exit", "MES", price=6010)
        assert x["result"] == "closed"
        rig.eng.notifier.wait(5)
    assert rig.eng.notifier.telegram_failed == 2
    assert len(rig.rec.calls) == 2
    assert TG_TOKEN not in caplog.text


def test_telegram_http_error_does_not_log_token(rig, caplog):
    import urllib.error
    rig.tg.fail = urllib.error.HTTPError(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", 401, "Unauthorized",
                                         {}, None)
    with caplog.at_level(logging.WARNING):
        rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
        rig.eng.notifier.wait(5)
    assert rig.eng.notifier.telegram_failed == 1
    assert TG_TOKEN not in caplog.text and "HTTP 401" in caplog.text


def test_telegram_non_2xx_counts_as_failure(rig):
    rig.tg.status = 400
    rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    rig.eng.notifier.wait(5)
    assert rig.eng.notifier.telegram_failed == 1 and rig.eng.notifier.telegram_sent == 0


def test_slow_telegram_does_not_block_execution(rig):
    rig.tg.delay = 3.0
    t0 = time.monotonic()
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5995, target=6010)
    assert b["status"] == "accepted"
    assert time.monotonic() - t0 < 1.5
    rig.eng.notifier.wait(5)
    assert len(rig.tg.calls) == 1
