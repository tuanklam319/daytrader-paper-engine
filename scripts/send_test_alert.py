#!/usr/bin/env python3
"""Send one alert to the engine (uses WEBHOOK_SECRET from .env).
python scripts/send_test_alert.py --action entry_long --symbol MES --entry 7050 --stop 7045 --target 7060 [--url URL] [--strategy SMOKE_TEST]"""
import argparse, json, os, sys
from datetime import datetime, timezone
from pathlib import Path
import httpx
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.config import load_env_file
load_env_file()
ap = argparse.ArgumentParser()
ap.add_argument("--url", default="http://127.0.0.1:8787/webhook")
ap.add_argument("--strategy", default="SMOKE_TEST"); ap.add_argument("--symbol", default="MES")
ap.add_argument("--action", default="entry_long"); ap.add_argument("--qty", type=int, default=1)
ap.add_argument("--entry", type=float); ap.add_argument("--stop", type=float); ap.add_argument("--target", type=float)
ap.add_argument("--price", type=float); ap.add_argument("--secret", default=None)
a = ap.parse_args()
p = {"secret": a.secret if a.secret is not None else os.environ.get("WEBHOOK_SECRET", ""), "strategy_id": a.strategy,
     "symbol": a.symbol, "action": a.action, "qty": a.qty, "entry": a.entry, "stop": a.stop, "target": a.target,
     "price": a.price, "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
p = {k: v for k, v in p.items() if v is not None}
r = httpx.post(a.url, json=p, timeout=15)
print(r.status_code, json.dumps(r.json(), indent=1))
