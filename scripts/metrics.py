#!/usr/bin/env python3
"""Performance metrics from the journal.  python scripts/metrics.py [--db PATH] [--since YYYY-MM-DD] [--until ...] [--json] [--out FILE]"""
import argparse, json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.config import ROOT
from tradeengine.journal import Journal
from tradeengine.reporting import full_report, report_md

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=os.environ.get("ENGINE_DB") or str(ROOT / "data" / "journal.sqlite"))
ap.add_argument("--since"); ap.add_argument("--until"); ap.add_argument("--json", action="store_true"); ap.add_argument("--out")
a = ap.parse_args()
rep = full_report(Journal(a.db), a.since, a.until)
txt = json.dumps(rep, indent=1) if a.json else report_md(rep)
if a.out:
    Path(a.out).write_text(txt)
print(txt)
