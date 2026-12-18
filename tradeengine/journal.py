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
CREATE TABLE IF NOT EXISTS prop_accounts(
  id INTEGER PRIMARY KEY,
  firm_name TEXT NOT NULL,
  account_label TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'follower',
  stage TEXT NOT NULL DEFAULT 'paper',
  bridge TEXT NOT NULL DEFAULT 'sim',
  account_size REAL NOT NULL DEFAULT 50000.0,
  dd_limit REAL NOT NULL DEFAULT 2000.0,
  daily_loss_limit REAL NOT NULL DEFAULT 1000.0,
  consistency_rule TEXT DEFAULT '',
  external_account_id TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'planned',
  notes TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tradovate_connections(
  id INTEGER PRIMARY KEY,
  label TEXT NOT NULL DEFAULT 'Tradovate',
  connection_method TEXT NOT NULL DEFAULT 'tradovate_api',
  environment TEXT NOT NULL DEFAULT 'demo',
  username TEXT DEFAULT '',
  app_id TEXT DEFAULT '',
  app_version TEXT DEFAULT '1.0',
  cid TEXT DEFAULT '',
  device_id TEXT DEFAULT '',
  account_id TEXT DEFAULT '',
  account_spec TEXT DEFAULT '',
  crosstrade_webhook_url TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'not_connected',
  last_tested_at TEXT DEFAULT '',
  last_test_message TEXT DEFAULT '',
  discovered_accounts_json TEXT DEFAULT '[]',
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS tradesyncer_groups(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  lead_account_id INTEGER,
  lead_label TEXT DEFAULT '',
  cockpit_url TEXT DEFAULT '',
  copy_mode TEXT NOT NULL DEFAULT 'exact_1x',
  sync_daily_stop INTEGER NOT NULL DEFAULT 1,
  auto_flatten_followers INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'planned',
  notes TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tradesyncer_followers(
  id INTEGER PRIMARY KEY,
  group_id INTEGER NOT NULL,
  prop_account_id INTEGER,
  firm_name TEXT DEFAULT '',
  account_label TEXT DEFAULT '',
  tradovate_account_spec TEXT DEFAULT '',
  contract_multiplier REAL NOT NULL DEFAULT 1.0,
  max_contracts INTEGER NOT NULL DEFAULT 3,
  enabled INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'planned',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prop_account_rules(
  account_id INTEGER PRIMARY KEY,
  phase TEXT DEFAULT 'Evaluation',
  account_size REAL,
  profit_target REAL,
  max_drawdown REAL,
  drawdown_type TEXT DEFAULT '',
  daily_loss_limit REAL,
  max_contracts_micro INTEGER,
  max_contracts_mini INTEGER,
  consistency_rule TEXT DEFAULT '',
  min_trading_days TEXT DEFAULT '',
  news_trading_rule TEXT DEFAULT '',
  overnight_holding_rule TEXT DEFAULT '',
  automation_copy_rule TEXT DEFAULT '',
  payout_rules TEXT DEFAULT '',
  portal_url TEXT DEFAULT '',
  rules_source_url TEXT DEFAULT '',
  sync_status TEXT NOT NULL DEFAULT 'not_synced',
  last_synced_at TEXT DEFAULT '',
  raw_restrictions_notes TEXT DEFAULT '',
  catalog_key TEXT DEFAULT '',
  portal_account_number TEXT DEFAULT '',
  portal_balance REAL,
  portal_drawdown_floor REAL,
  updated_at TEXT
);
"""

PROP_ACCOUNT_FIELDS = {
    "firm_name", "account_label", "role", "stage", "bridge",
    "account_size", "dd_limit", "daily_loss_limit", "consistency_rule",
    "external_account_id", "status", "notes",
}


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
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(tradesyncer_groups)").fetchall()}
        if "copier_provider" not in cols:
            self.db.execute("ALTER TABLE tradesyncer_groups ADD COLUMN copier_provider TEXT NOT NULL DEFAULT 'builtin_engine'")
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

    # --- prop firm accounts (metadata & connection plan only)
    def list_prop_accounts(self) -> list[dict]:
        return self.q(
            "SELECT * FROM prop_accounts ORDER BY CASE role WHEN 'lead' THEN 0 ELSE 1 END, id ASC"
        )

    def get_prop_account(self, account_id: int) -> dict | None:
        rows = self.q("SELECT * FROM prop_accounts WHERE id=?", (account_id,))
        return rows[0] if rows else None

    def create_prop_account(self, data: dict) -> dict:
        now = utcnow_iso()
        row = {k: v for k, v in data.items() if k in PROP_ACCOUNT_FIELDS}
        row["created_at"] = now
        row["updated_at"] = now
        aid = self._ins("prop_accounts", row)
        return self.get_prop_account(aid)

    def update_prop_account(self, account_id: int, updates: dict) -> dict | None:
        existing = self.get_prop_account(account_id)
        if not existing:
            return None
        row = {k: v for k, v in updates.items() if k in PROP_ACCOUNT_FIELDS and v is not None}
        if row:
            row["updated_at"] = utcnow_iso()
            self._upd("prop_accounts", account_id, row)
        return self.get_prop_account(account_id)

    def delete_prop_account(self, account_id: int) -> bool:
        with self.lock:
            cur = self.db.execute("DELETE FROM prop_accounts WHERE id=?", (account_id,))
            self.db.commit()
            return cur.rowcount > 0

    # --- Tradovate connection config (non-secret only)
    def get_tradovate_connection(self) -> dict:
        rows = self.q("SELECT * FROM tradovate_connections WHERE id=1")
        if not rows:
            with self.lock:
                self.db.execute("INSERT OR IGNORE INTO tradovate_connections(id, updated_at) VALUES(1, ?)", (utcnow_iso(),))
                self.db.commit()
            rows = self.q("SELECT * FROM tradovate_connections WHERE id=1")
        row = rows[0]
        try:
            row["discovered_accounts"] = json.loads(row.get("discovered_accounts_json") or "[]")
        except Exception:
            row["discovered_accounts"] = []
        row.pop("discovered_accounts_json", None)
        return row

    def save_tradovate_connection(self, data: dict) -> dict:
        self.get_tradovate_connection()
        row = {k: v for k, v in data.items() if k in TRADOVATE_FIELDS}
        if "discovered_accounts" in data:
            row["discovered_accounts_json"] = json.dumps(data["discovered_accounts"])
        row["updated_at"] = utcnow_iso()
        self._upd("tradovate_connections", 1, row)
        return self.get_tradovate_connection()

    # --- Tradesyncer
    def list_ts_groups(self) -> list[dict]:
        groups = [_boolify(g, ("sync_daily_stop", "auto_flatten_followers"))
                  for g in self.q("SELECT * FROM tradesyncer_groups ORDER BY id")]
        followers = self.list_ts_followers()
        for g in groups:
            g["followers"] = [f for f in followers if f["group_id"] == g["id"]]
        return groups

    def get_ts_group(self, gid):
        return next((g for g in self.list_ts_groups() if g["id"] == gid), None)

    def create_ts_group(self, data):
        now = utcnow_iso()
        row = {k: (int(v) if isinstance(v, bool) else v) for k, v in data.items() if k in TS_GROUP_FIELDS}
        row.update(created_at=now, updated_at=now)
        return self.get_ts_group(self._ins("tradesyncer_groups", row))

    def update_ts_group(self, gid, updates):
        if not self.q("SELECT 1 FROM tradesyncer_groups WHERE id=?", (gid,)):
            return None
        row = {k: (int(v) if isinstance(v, bool) else v) for k, v in updates.items()
               if k in TS_GROUP_FIELDS and v is not None}
        if row:
            row["updated_at"] = utcnow_iso()
            self._upd("tradesyncer_groups", gid, row)
        return self.get_ts_group(gid)

    def delete_ts_group(self, gid) -> bool:
        with self.lock:
            self.db.execute("DELETE FROM tradesyncer_followers WHERE group_id=?", (gid,))
            cur = self.db.execute("DELETE FROM tradesyncer_groups WHERE id=?", (gid,))
            self.db.commit()
            return cur.rowcount > 0

    def list_ts_followers(self, group_id=None) -> list[dict]:
        if group_id is None:
            rows = self.q("SELECT * FROM tradesyncer_followers ORDER BY group_id, id")
        else:
            rows = self.q("SELECT * FROM tradesyncer_followers WHERE group_id=? ORDER BY id", (group_id,))
        return [_boolify(r, ("enabled",)) for r in rows]

    def get_ts_follower(self, fid):
        r = self.list_ts_followers()
        return next((f for f in r if f["id"] == fid), None)

    def create_ts_follower(self, data):
        now = utcnow_iso()
        row = {k: (int(v) if isinstance(v, bool) else v) for k, v in data.items() if k in TS_FOLLOWER_FIELDS}
        row.update(created_at=now, updated_at=now)
        return self.get_ts_follower(self._ins("tradesyncer_followers", row))

    def update_ts_follower(self, fid, updates):
        if not self.get_ts_follower(fid):
            return None
        row = {k: (int(v) if isinstance(v, bool) else v) for k, v in updates.items()
               if k in TS_FOLLOWER_FIELDS and v is not None}
        if row:
            row["updated_at"] = utcnow_iso()
            self._upd("tradesyncer_followers", fid, row)
        return self.get_ts_follower(fid)

    def delete_ts_follower(self, fid) -> bool:
        with self.lock:
            cur = self.db.execute("DELETE FROM tradesyncer_followers WHERE id=?", (fid,))
            self.db.commit()
            return cur.rowcount > 0


TRADOVATE_FIELDS = {
    "label", "connection_method", "environment", "username", "app_id", "app_version", "cid", "device_id",
    "account_id", "account_spec", "crosstrade_webhook_url", "status", "last_tested_at", "last_test_message",
    "discovered_accounts_json",
}
TS_GROUP_FIELDS = {"copier_provider", "name", "lead_account_id", "lead_label", "cockpit_url", "copy_mode", "sync_daily_stop",
                   "auto_flatten_followers", "status", "notes"}
TS_FOLLOWER_FIELDS = {"group_id", "prop_account_id", "firm_name", "account_label", "tradovate_account_spec",
                      "contract_multiplier", "max_contracts", "enabled", "status"}

def _boolify(row, keys):
    for k in keys:
        if k in row:
            row[k] = bool(row[k])
    return row


def seed_tradesyncer(j):
    """Idempotent: seed Tuan's planned MNQ V3c copy-trading setup only when no groups exist."""
    if j.q("SELECT 1 FROM tradesyncer_groups LIMIT 1"):
        return False
    gid = j.create_ts_group({
        "name": "MNQ V3c — 50K Prop Scaling", "copier_provider": "builtin_engine", "lead_label": "MyFundedFutures Builder 50K (Tradovate Lead)",
        "copy_mode": "exact_1x", "sync_daily_stop": True, "auto_flatten_followers": True, "status": "planned",
        "notes": "Plan: TradingView V3c MNQ -> Paper Engine -> Tradovate lead -> Tradesyncer -> followers. "
                 "Enable only after V3c is proven in paper trading and Tuan approves.",
    })["id"]
    for firm, label in (("FundedNext Futures", "FundedNext Flex 50K"), ("Lucid Trading", "LucidFlex 50K")):
        j.create_ts_follower({"group_id": gid, "firm_name": firm, "account_label": label,
                              "contract_multiplier": 1.0, "max_contracts": 3, "enabled": True, "status": "planned"})
    return True


RULES_COLUMNS = {
    "phase", "account_size", "profit_target", "max_drawdown", "drawdown_type", "daily_loss_limit",
    "max_contracts_micro", "max_contracts_mini", "consistency_rule", "min_trading_days", "news_trading_rule",
    "overnight_holding_rule", "automation_copy_rule", "payout_rules", "portal_url", "rules_source_url",
    "sync_status", "last_synced_at", "raw_restrictions_notes", "catalog_key", "portal_account_number",
    "portal_balance", "portal_drawdown_floor",
}


def _rules_methods():
    def get_account_rules(self, account_id):
        r = self.q("SELECT * FROM prop_account_rules WHERE account_id=?", (account_id,))
        return r[0] if r else None

    def save_account_rules(self, account_id, data: dict):
        row = {k: v for k, v in data.items() if k in RULES_COLUMNS}
        row["updated_at"] = utcnow_iso()
        with self.lock:
            if self.db.execute("SELECT 1 FROM prop_account_rules WHERE account_id=?", (account_id,)).fetchone():
                sets = ",".join(f"{k}=?" for k in row)
                self.db.execute(f"UPDATE prop_account_rules SET {sets} WHERE account_id=?", [*row.values(), account_id])
            else:
                row["account_id"] = account_id
                cols = ",".join(row)
                self.db.execute(f"INSERT INTO prop_account_rules({cols}) VALUES({','.join('?' for _ in row)})",
                                list(row.values()))
            self.db.commit()
        return self.get_account_rules(account_id)

    def delete_account_rules(self, account_id):
        with self.lock:
            self.db.execute("DELETE FROM prop_account_rules WHERE account_id=?", (account_id,))
            self.db.commit()

    Journal.get_account_rules = get_account_rules
    Journal.save_account_rules = save_account_rules
    Journal.delete_account_rules = delete_account_rules


_rules_methods()
