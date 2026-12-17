"""Tests for the live Paper Trading & Prop Accounts dashboard and API endpoints."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_engine import ADMIN, SECRET, Rig, bar, et


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.client.__exit__(None, None, None)


def test_dashboard_html_served_at_root(rig):
    r = rig.client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "Day Trader — Paper Trading &amp; Prop Accounts" in r.text
    assert "PAPER ONLY" in r.text
    assert "/api/dashboard" in r.text
    assert "/api/trades.csv" in r.text


def test_dashboard_api_empty_state_and_no_secret_leak(rig):
    # Send an invalid-payload webhook and a valid rejected webhook to ensure secrets never leak
    rig.clock.set_et(2027, 1, 6, 8, 0)  # outside entry window -> rejected
    rig.alert("entry_long", "MNQ", qty=1, entry=21000, stop=20980, target=21040)
    rig.client.post("/webhook", json={"secret": SECRET, "strategy_id": "V3c", "symbol": "MNQ", "action": "bad_action"})

    r = rig.client.get("/api/dashboard")
    assert r.status_code == 200
    raw = r.text
    assert SECRET not in raw
    assert ADMIN not in raw

    d = r.json()
    assert d["mode"]["paper_only"] is True
    assert d["mode"]["broker"] == "sim"
    assert d["account"]["balance"] == 50000.0
    assert d["account"]["start_balance"] == 50000.0
    assert d["account"]["dd_buffer"] == 2000.0
    assert d["account"]["internal_daily_stop"] == 600.0
    assert d["account"]["firm_daily_limit"] == 1000.0
    assert d["metrics"]["total_trades"] == 0
    assert d["metrics"]["win_rate"] is None
    assert len(d["equity_curve"]) == 1
    assert d["equity_curve"][0]["balance"] == 50000.0
    assert d["open_positions"] == []
    assert d["trades"] == []
    assert len(d["signals"]) >= 2
    assert "raw_json" not in d["signals"][0]
    assert d["prop_accounts"] == []


def test_dashboard_api_with_closed_trade_and_csv(rig):
    rig.clock.set_et(2027, 1, 6, 10, 0)
    code, b = rig.alert("entry_long", "MES1!", qty=2, entry=6000, stop=5995, target=6010, strategy="V3c")
    assert code == 200 and b["status"] == "accepted"

    # While position is open
    open_d = rig.client.get("/api/dashboard").json()
    assert len(open_d["open_positions"]) == 1
    assert open_d["open_positions"][0]["symbol"] == "MES"
    assert open_d["open_positions"][0]["direction_label"] == "Long"

    # Close at target
    rig.feed.set_bars("MES", [bar(et(2027, 1, 6, 10, 1), 6001, 6010.25, 6000, 6010)])
    rig.clock.set_et(2027, 1, 6, 10, 2)
    rig.step()

    d = rig.client.get("/api/dashboard").json()
    assert d["open_positions"] == []
    assert d["metrics"]["total_trades"] == 1
    assert d["metrics"]["wins"] == 1
    assert d["metrics"]["losses"] == 0
    assert d["metrics"]["win_rate"] == 100.0
    assert d["metrics"]["net_pnl"] == pytest.approx(95.02)
    assert len(d["equity_curve"]) == 2
    assert d["equity_curve"][1]["balance"] == pytest.approx(50095.02)
    assert len(d["trades"]) == 1
    assert d["trades"][0]["strategy_id"] == "V3c"
    assert SECRET not in json.dumps(d)

    # CSV download
    csv_r = rig.client.get("/api/trades.csv")
    assert csv_r.status_code == 200
    assert "text/csv" in csv_r.headers.get("content-type", "")
    lines = csv_r.text.strip().splitlines()
    assert len(lines) == 2
    assert "strategy_id" in lines[0] and "net_pnl" in lines[0]
    assert "V3c" in lines[1] and "95.02" in lines[1]


def test_prop_accounts_auth_and_crud(rig):
    payload = {
        "firm_name": "MyFundedFutures",
        "account_label": "Builder 50K",
        "role": "lead",
        "stage": "eval",
        "bridge": "crosstrade",
        "account_size": 50000,
        "dd_limit": 2000,
        "daily_loss_limit": 1000,
        "consistency_rule": "50% funded",
        "external_account_id": "MFFU-50K-01",
        "status": "planned",
        "notes": "CrossTrade -> Tradovate",
    }

    # Unauthorized without admin token or with wrong token
    assert rig.client.post("/api/accounts", json=payload).status_code == 401
    assert rig.client.post("/api/accounts", json=payload, headers={"x-admin-token": "wrong"}).status_code == 401
    assert rig.client.patch("/api/accounts/1", json={"status": "paused"}).status_code == 401
    assert rig.client.delete("/api/accounts/1").status_code == 401

    headers = {"x-admin-token": ADMIN}

    # Create
    cr = rig.client.post("/api/accounts", json=payload, headers=headers)
    assert cr.status_code == 201
    acc = cr.json()["account"]
    aid = acc["id"]
    assert acc["firm_name"] == "MyFundedFutures"
    assert acc["role"] == "lead"
    assert acc["status"] == "planned"

    # Visible in /api/dashboard and engine remains strictly paper_only
    dash = rig.client.get("/api/dashboard").json()
    assert dash["mode"]["paper_only"] is True
    assert dash["mode"]["broker"] == "sim"
    assert len(dash["prop_accounts"]) == 1
    assert dash["prop_accounts"][0]["id"] == aid

    # Update
    ur = rig.client.patch(f"/api/accounts/{aid}", json={"status": "paused", "notes": "Waiting on eval"}, headers=headers)
    assert ur.status_code == 200
    assert ur.json()["account"]["status"] == "paused"
    assert ur.json()["account"]["notes"] == "Waiting on eval"

    # 404 on unknown id
    assert rig.client.patch("/api/accounts/9999", json={"status": "active"}, headers=headers).status_code == 404
    assert rig.client.delete("/api/accounts/9999", headers=headers).status_code == 404

    # Delete
    dr = rig.client.delete(f"/api/accounts/{aid}", headers=headers)
    assert dr.status_code == 200
    assert dr.json()["deleted_id"] == aid
    assert rig.client.get("/api/dashboard").json()["prop_accounts"] == []
