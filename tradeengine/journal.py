import json
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, received_at TEXT, strategy_id TEXT, symbol TEXT, action TEXT, qty INTEGER,
  entry REAL, stop REAL, target REAL, alert_ts TEXT, dedupe_key TEXT, trading_day TEXT,
  status TEXT, reason TEXT, raw_json TEXT);
CREATE INDEX IF NOT EXISTS ix_sig_dedupe ON signals(dedupe_key);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, signal_id INTEGER, ts TEXT, broker TEXT, symbol TEXT, side TEXT, qty INTEGER,
  order_type TEXT, price REAL, stop REAL, target REAL, status TEXT, broker_ref TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY, order_id INTEGER, trade_id INTEGER, ts TEXT, symbol TEXT, side TEXT, qty INTEGER,
  price REAL, fee REAL, kind TEXT, price_source TEXT, simulated INTEGER);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, strategy_id TEXT, symbol TEXT, direction TEXT, qty INTEGER,
  entry_ts TEXT, entry_price REAL, stop REAL, target REAL, initial_risk_usd REAL,
  exit_ts TEXT, exit_price REAL, exit_reason TEXT, gross_pnl REAL, fees REAL, net_pnl REAL, r_multiple REAL,
  trading_day TEXT, status TEXT, broker TEXT, signal_id INTEGER);
CREATE TABLE IF NOT EXISTS risk_events(
  id INTEGER PRIMARY KEY, ts TEXT, trading_day TEXT, type TEXT, severity TEXT, detail TEXT, signal_id INTEGER);
CREATE TABLE IF NOT EXISTS equity(
  id INTEGER PRIMARY KEY, ts TEXT, trading_day TEXT, balance REAL, hwm REAL, threshold REAL, event TEXT);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
"""


def utcnow_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Journal:
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def _ins(self, table, row: dict) -> int:
        cols = ",".join(row)
        q = ",".join("?" for _ in row)
        with self.lock:
            cur = self.db.execute(f"INSERT INTO {table}({cols}) VALUES({q})", list(row.values()))
            self.db.commit()
            return cur.lastrowid

    def _upd(self, table, rid, row: dict):
        sets = ",".join(f"{k}=?" for k in row)
        with self.lock:
            self.db.execute(f"UPDATE {table} SET {sets} WHERE id=?", [*row.values(), rid])
            self.db.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    # --- typed helpers
    def signal(self, **row):
        if "raw_json" in row and not isinstance(row["raw_json"], str):
            row["raw_json"] = json.dumps(row["raw_json"])
        return self._ins("signals", row)

    def signal_status(self, sid, status, reason=None):
        self._upd("signals", sid, {"status": status, "reason": reason})

    def order(self, **row):
        return self._ins("orders", row)

    def fill(self, **row):
        return self._ins("fills", row)

    def trade_open(self, **row):
        return self._ins("trades", {**row, "status": "open"})

    def trade_close(self, tid, **row):
        self._upd("trades", tid, {**row, "status": "closed"})

    def risk_event(self, ts, day, type_, detail, severity="warn", signal_id=None):
        if not isinstance(detail, str):
            detail = json.dumps(detail)
        return self._ins("risk_events", {"ts": ts, "trading_day": day, "type": type_, "severity": severity,
                                         "detail": detail, "signal_id": signal_id})

    def equity(self, ts, day, balance, hwm, threshold, event):
        return self._ins("equity", {"ts": ts, "trading_day": day, "balance": balance, "hwm": hwm,
                                    "threshold": threshold, "event": event})

    def dedupe_seen(self, key) -> bool:
        return bool(self.q("SELECT 1 FROM signals WHERE dedupe_key=? AND status!='rejected_duplicate' LIMIT 1", (key,)))

    def kv_get(self, key):
        r = self.q("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(r[0]["value"]) if r else None

    def kv_set(self, key, value):
        with self.lock:
            self.db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(value)))
            self.db.commit()
