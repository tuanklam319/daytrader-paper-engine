#!/usr/bin/env python3
"""Local control: python scripts/ctl.py status|kill|unkill|flatten [--reason R] [--url http://127.0.0.1:8787]"""
import argparse, json, os, sys
from pathlib import Path
import httpx
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradeengine.config import load_env_file
load_env_file()
ap = argparse.ArgumentParser()
ap.add_argument("cmd", choices=["status", "kill", "unkill", "flatten"])
ap.add_argument("--reason", default="manual"); ap.add_argument("--url", default="http://127.0.0.1:8787")
a = ap.parse_args()
h = {"X-Admin-Token": os.environ.get("ADMIN_TOKEN", "")}
if a.cmd == "status":
    r = httpx.get(a.url + "/status", headers=h)
else:
    r = httpx.post(a.url + f"/admin/{a.cmd}", headers=h, params={"reason": a.reason} if a.cmd == "kill" else None)
print(r.status_code); print(json.dumps(r.json(), indent=1))
