#!/usr/bin/env python3
"""Daily summary.  python scripts/daily_summary.py [--day YYYY-MM-DD] [--db PATH]  -> reports/daily/DAY.md"""
import argparse, os, sys
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.config import ROOT
from tradeengine.journal import Journal
from tradeengine.reporting import write_daily_summary

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=os.environ.get("ENGINE_DB") or str(ROOT / "data" / "journal.sqlite"))
ap.add_argument("--day"); ap.add_argument("--out-dir", default=str(ROOT / "reports" / "daily"))
a = ap.parse_args()
j = Journal(a.db)
day = a.day or (j.kv_get("state") or {}).get("day") or datetime.now(timezone.utc).date().isoformat()
p = write_daily_summary(j, day, a.out_dir)
print(p.read_text()); print(f"[written to {p}]")
