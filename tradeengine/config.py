import copy
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Everything here is a PLACEHOLDER for a generic 50K prop evaluation, pending prop firm selection.
DEFAULTS = {
    "account": {"name": "PLACEHOLDER-50K-EVAL", "starting_balance": 50000.0},
    "risk": {
        "daily_loss_limit": 1000.0,         # firm hard limit (realized + open P&L)
        "internal_daily_stop": 600.0,       # our own stop: lock the day at -$600 incl. open P&L
        "daily_loss_buffer": 0.0,           # extra sizing cushion before the internal stop
        "trailing_drawdown": 2000.0,
        "trailing_mode": "eod",             # "eod": high-water mark set from end-of-day balance but breach
                                            # checked intraday incl. open P&L; "intraday": HWM follows open equity
        "trail_lock_balance": 50000.0,      # threshold stops trailing here (0 = never locks)
        "max_contracts": {"MES": 5, "MNQ": 3},
        "mes_equivalent": {"MES": 1.0, "MNQ": 2.5},
        "max_total_mes_equiv": 5.0,
        "max_mnq_only_mes_equiv": 7.5,  # MNQ-only books: up to 3 MNQ (3 x 2.5)
        "max_total_micros": 30,             # firm cap on total micro contracts (MES + MNQ)
        "min_hold_sec": 10,                 # never close a position held < 10 s (exits are deferred)
        "block_correlated_hedge": True,     # no MES long vs MNQ short (or vice versa)
        "max_risk_per_trade": 250.0,
        "size_down_to_fit": True,
        "max_trades_per_day": 6,
        "max_consecutive_losses": 3,
        "require_stop": True,
        "max_alert_age_sec": 90,
        "max_future_skew_sec": 30,
    },
    "session": {
        "rollover": "18:00",                # CME/prop trading-day rollover, ET
        "entry_start": "09:30",
        "entry_end": "15:45",
        "flatten_time": "15:55",
        "firm_flatten_deadline": "16:00",   # informational: firm requires flat by this time
        "summary_time": "16:05",
    },
    "positions": {"on_opposite_entry": "reverse"},   # "reverse" or "reject"
    "news": {"file": "config/news_blackouts.toml", "flatten_at_window_start": False},
    "sim": {"slippage_ticks": 1, "fee_per_side": 0.62, "price_feed": "yahoo", "poll_sec": 5},
    "server": {"background": True, "loop_sec": 5},
}


def deep_merge(a: dict, b: dict) -> dict:
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            deep_merge(a[k], v)
        else:
            a[k] = v
    return a


def load_config(path=None, overrides=None) -> dict:
    p = Path(path or os.environ.get("ENGINE_CONFIG") or ROOT / "config" / "engine.toml")
    cfg = copy.deepcopy(DEFAULTS)
    if p.exists():
        deep_merge(cfg, tomllib.loads(p.read_text()))
    if overrides:
        deep_merge(cfg, overrides)
    return cfg


def load_env_file(path=None):
    p = Path(path or ROOT / ".env")
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
