"""Tests for Tradovate connection module, multi-account copier, and prop firm rules sync."""
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.test_engine import ADMIN, SECRET, Rig
from tradeengine import prop_rules, tradovate

H = {"x-admin-token": ADMIN}
TV_ENV = ("TRADOVATE_USERNAME", "TRADOVATE_PASSWORD", "TRADOVATE_APP_ID", "TRADOVATE_CID", "TRADOVATE_SECRET",
          "CROSSTRADE_API_KEY", "ALLOW_LIVE_EXECUTION")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    for k in TV_ENV:
        monkeypatch.delenv(k, raising=False)
    r = Rig(tmp_path)
    yield r
    r.client.__exit__(None, None, None)


def test_tradovate_public_config_and_admin_auth(rig):
    r = rig.client.get("/api/connections/tradovate")
    assert r.status_code == 200
    d = r.json()
    assert d["environment"] == "demo" and d["status_pill"] == "Not Connected · Ready"
    assert d["allow_live_execution"] is False and d["paper_only"] is True
    assert set(d["env_configured"]) >= {"TRADOVATE_PASSWORD", "TRADOVATE_SECRET", "CROSSTRADE_API_KEY"}
    assert rig.client.post("/api/connections/tradovate", json={"label": "x"}).status_code == 401
    assert rig.client.post("/api/connections/tradovate/test").status_code == 401
    ok = rig.client.post("/api/connections/tradovate", headers=H,
                         json={"label": "MFFU Tradovate", "username": "tuan", "environment": "demo"})
    assert ok.status_code == 200 and ok.json()["connection"]["username"] == "tuan"


def test_tradovate_rejects_secret_fields(rig):
    for bad in ({"password": "p"}, {"api_secret": "s"}, {"access_token": "t"}, {"TRADOVATE_PASSWORD": "p"}):
        r = rig.client.post("/api/connections/tradovate", headers=H, json=bad)
        assert r.status_code == 422
    cols = [c["name"] for c in rig.j.q("SELECT * FROM pragma_table_info('tradovate_connections')")]
    assert not any("password" in c or "secret" in c or "token" in c for c in cols)


def test_tradovate_test_missing_env_lists_names(rig):
    r = rig.client.post("/api/connections/tradovate/test", headers=H)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is False
    assert d["missing_env"] == ["TRADOVATE_USERNAME", "TRADOVATE_PASSWORD", "TRADOVATE_CID", "TRADOVATE_SECRET"]
    assert "TRADOVATE_PASSWORD" in d["message"] and "Render" in d["message"]
    assert d["connection"]["status"] == "not_connected"


def _mock_tradovate(monkeypatch, seen):
    def handler(request: httpx.Request):
        seen.append(str(request.url))
        if request.url.path.endswith("/auth/accesstokenrequest"):
            body = json.loads(request.content)
            assert body["password"] == "pw-secret-123" and body["sec"] == "api-secret-456"
            return httpx.Response(200, json={"accessToken": "tok-secret-789", "userId": 1})
        if request.url.path.endswith("/account/list"):
            assert request.headers["authorization"] == "Bearer tok-secret-789"
            return httpx.Response(200, json=[{"id": 101, "name": "MFFUEV123", "accountType": "Customer", "active": True},
                                             {"id": 102, "name": "FN456", "accountType": "Customer", "active": True}])
        return httpx.Response(404)
    real = httpx.AsyncClient

    def fake(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(tradovate.httpx, "AsyncClient", fake)


def test_tradovate_mocked_auth_and_accounts_no_secret_leak(rig, monkeypatch):
    monkeypatch.setenv("TRADOVATE_USERNAME", "tuan")
    monkeypatch.setenv("TRADOVATE_PASSWORD", "pw-secret-123")
    monkeypatch.setenv("TRADOVATE_CID", "1234")
    monkeypatch.setenv("TRADOVATE_SECRET", "api-secret-456")
    seen = []
    _mock_tradovate(monkeypatch, seen)
    r = rig.client.post("/api/connections/tradovate/test", headers=H)
    d = r.json()
    assert d["ok"] is True and d["environment_used"] == "demo"
    assert seen[0].startswith("https://demo.tradovateapi.com/v1/auth/accesstokenrequest")
    assert d["connection"]["status_pill"] == "Demo Connected"
    assert [a["name"] for a in d["connection"]["discovered_accounts"]] == ["MFFUEV123", "FN456"]
    blob = r.text + rig.client.get("/api/connections/tradovate").text + rig.client.get("/api/dashboard").text
    for s in ("pw-secret-123", "api-secret-456", "tok-secret-789", SECRET, ADMIN):
        assert s not in blob
    stored = json.dumps(rig.j.q("SELECT * FROM tradovate_connections"))
    for s in ("pw-secret-123", "api-secret-456", "tok-secret-789"):
        assert s not in stored


def test_tradovate_live_lock(rig, monkeypatch):
    monkeypatch.setenv("TRADOVATE_USERNAME", "tuan")
    monkeypatch.setenv("TRADOVATE_PASSWORD", "pw-secret-123")
    monkeypatch.setenv("TRADOVATE_CID", "1234")
    monkeypatch.setenv("TRADOVATE_SECRET", "api-secret-456")
    assert rig.client.post("/api/connections/tradovate", headers=H, json={"environment": "live"}).status_code == 200
    seen = []
    _mock_tradovate(monkeypatch, seen)
    d = rig.client.post("/api/connections/tradovate/test", headers=H).json()
    assert d["environment_used"] == "demo"
    assert all("live.tradovateapi.com" not in u for u in seen)
    assert "locked" in d["message"]
    assert rig.client.get("/api/connections/tradovate").json()["status_pill"] == "Live Locked"
    # even if unlocked, broker routing stays sim
    monkeypatch.setenv("ALLOW_LIVE_EXECUTION", "true")
    seen.clear()
    d = rig.client.post("/api/connections/tradovate/test", headers=H).json()
    assert d["environment_used"] == "live" and seen[0].startswith("https://live.tradovateapi.com/")
    dash = rig.client.get("/api/dashboard").json()
    assert dash["mode"]["paper_only"] is True and dash["mode"]["broker"] == "sim"


def test_crosstrade_url_validation(rig):
    assert rig.client.post("/api/connections/tradovate", headers=H,
                           json={"crosstrade_webhook_url": "http://evil.example/x"}).status_code == 422
    assert rig.client.post("/api/connections/tradovate", headers=H,
                           json={"connection_method": "crosstrade_webhook",
                                 "crosstrade_webhook_url": "https://app.crosstrade.io/v1/api/hook"}).status_code == 200
    d = rig.client.post("/api/connections/tradovate/test", headers=H).json()
    assert d["missing_env"] == ["CROSSTRADE_API_KEY"]


def test_copier_default_seed_and_alias(rig):
    g = rig.client.get("/api/tradesyncer").json()["groups"]
    c = rig.client.get("/api/copier").json()
    assert g == c["groups"] and c["default_provider"] == "builtin_engine"
    assert len(g) == 1
    assert g[0]["name"] == "MNQ V3c — 50K Prop Scaling"
    assert g[0]["copier_provider"] == "builtin_engine"
    assert g[0]["lead_label"].startswith("MyFundedFutures Builder 50K")
    assert [f["account_label"] for f in g[0]["followers"]] == ["FundedNext Flex 50K", "LucidFlex 50K"]
    assert all(f["contract_multiplier"] == 1.0 and f["max_contracts"] == 3 for f in g[0]["followers"])
    from tradeengine.journal import seed_tradesyncer
    assert seed_tradesyncer(rig.j) is False  # idempotent
    dash = rig.client.get("/api/dashboard").json()
    assert dash["tradesyncer"][0]["copier_provider"] == "builtin_engine"


def test_copier_crud_and_auth(rig):
    assert rig.client.post("/api/tradesyncer/groups", json={"name": "G2"}).status_code == 401
    assert rig.client.patch("/api/tradesyncer/groups/1", json={"status": "ready"}).status_code == 401
    assert rig.client.delete("/api/tradesyncer/groups/1").status_code == 401
    assert rig.client.post("/api/tradesyncer/followers", json={"group_id": 1, "account_label": "X"}).status_code == 401
    assert rig.client.patch("/api/tradesyncer/followers/1", json={"enabled": False}).status_code == 401
    assert rig.client.delete("/api/tradesyncer/followers/1").status_code == 401

    r = rig.client.patch("/api/tradesyncer/groups/1", headers=H, json={"copier_provider": "tradovate_group"})
    assert r.status_code == 200 and r.json()["group"]["copier_provider"] == "tradovate_group"
    assert rig.client.patch("/api/tradesyncer/groups/1", headers=H, json={"copier_provider": "live_yolo"}).status_code == 422
    cr = rig.client.post("/api/tradesyncer/groups", headers=H, json={"name": "Second group", "copier_provider": "tradesyncer"})
    assert cr.status_code == 201 and cr.json()["group"]["copier_provider"] == "tradesyncer"
    gid = cr.json()["group"]["id"]
    fr = rig.client.post("/api/tradesyncer/followers", headers=H,
                         json={"group_id": gid, "firm_name": "Topstep", "account_label": "Topstep 50K", "contract_multiplier": 2})
    assert fr.status_code == 201
    fid = fr.json()["follower"]["id"]
    up = rig.client.patch(f"/api/tradesyncer/followers/{fid}", headers=H, json={"enabled": False, "max_contracts": 5})
    assert up.json()["follower"]["enabled"] is False and up.json()["follower"]["max_contracts"] == 5
    assert rig.client.post("/api/tradesyncer/followers", headers=H, json={"group_id": 999, "account_label": "X"}).status_code == 404
    assert rig.client.delete(f"/api/tradesyncer/followers/{fid}", headers=H).status_code == 200
    assert rig.client.delete(f"/api/tradesyncer/groups/{gid}", headers=H).status_code == 200
    assert rig.client.delete("/api/tradesyncer/groups/999", headers=H).status_code == 404


def _add(rig, firm, label, size=50000):
    r = rig.client.post("/api/accounts", headers=H, json={"firm_name": firm, "account_label": label, "account_size": size})
    assert r.status_code == 201
    return r.json()["account"]


def test_rules_catalog_and_autopopulate(rig):
    c = rig.client.get("/api/rules/catalog").json()
    keys = {p["key"] for p in c["plans"]}
    assert {"mffu_builder_50k", "mffu_pro_100k", "fundednext_flex_50k", "lucid_flex_100k", "topstep_150k",
            "apex_eod_50k", "tpt_50k"} <= keys
    a = _add(rig, "MyFundedFutures", "Builder 50K")
    assert a["rules"]["sync_status"] == "catalog_matched"
    assert a["rules"]["profit_target"] == 3000 and a["rules"]["max_drawdown"] == 2000
    assert a["rules"]["drawdown_type"] == "EOD Trailing"
    f = _add(rig, "FundedNext Futures", "Flex 50K")
    assert f["rules"]["profit_target"] == 2500 and f["rules"]["max_drawdown"] == 1500
    u = _add(rig, "Unknown Firm", "Mystery")
    assert u["rules"]["sync_status"] == "not_synced"
    dash = rig.client.get("/api/dashboard").json()
    assert all("rules" in x for x in dash["prop_accounts"])


def test_pull_rules_admin_and_explicit_catalog_key(rig):
    u = _add(rig, "Unknown Firm", "Mystery 100K", 100000)
    assert rig.client.post(f"/api/accounts/{u['id']}/pull-rules", json={}).status_code == 401
    d = rig.client.post(f"/api/accounts/{u['id']}/pull-rules", headers=H, json={}).json()
    assert d["ok"] is False and d["rules"]["sync_status"] == "not_synced"
    d = rig.client.post(f"/api/accounts/{u['id']}/pull-rules", headers=H, json={"catalog_key": "topstep_100k"}).json()
    assert d["ok"] is True and d["rules"]["profit_target"] == 6000 and d["rules"]["sync_status"] == "catalog_matched"
    assert rig.client.post("/api/accounts/999/pull-rules", headers=H, json={}).status_code == 404
    assert rig.client.post(f"/api/accounts/{u['id']}/pull-rules", headers=H, json={"catalog_key": "nope"}).status_code == 422


def test_pull_rules_ssrf_guard(rig, monkeypatch):
    a = _add(rig, "Lucid Trading", "LucidFlex 50K")
    public = lambda host, port: [(2, 1, 6, "", ("8.8.8.8", 443))]
    private = lambda host, port: [(2, 1, 6, "", ("10.0.0.5", 443))]
    for url in ("http://example.com/rules", "https://localhost/x", "https://user:pw@example.com/"):
        with pytest.raises(prop_rules.UnsafeURL):
            prop_rules.check_public_https(url, resolver=public)
    with pytest.raises(prop_rules.UnsafeURL):
        prop_rules.check_public_https("https://internal.example/", resolver=private)
    with pytest.raises(prop_rules.UnsafeURL):
        prop_rules.check_public_https("https://example.com:8443/", resolver=public)
    assert prop_rules.check_public_https("https://example.com/rules", resolver=public)

    def handler(request):
        if request.url.path == "/redir":
            return httpx.Response(302, headers={"location": "https://127.0.0.1/secret"})
        return httpx.Response(200, text="<html><body><p>Profit target is $3,000.</p>"
                                        "<p>Max drawdown $2,000 end of day trailing.</p><script>ignore $1</script></body></html>")
    import asyncio
    res = asyncio.run(prop_rules.fetch_public_rules("https://example.com/rules", transport=httpx.MockTransport(handler), resolver=public))
    assert res["ok"] and "profit_target" in res["snippets"] and "max_drawdown" in res["snippets"]
    res = asyncio.run(prop_rules.fetch_public_rules("https://example.com/redir", transport=httpx.MockTransport(handler),
                                                    resolver=lambda h, p: [(2, 1, 6, "", ("127.0.0.1" if h == "127.0.0.1" else "8.8.8.8", 443))]))
    assert res["ok"] is False and res.get("blocked")

    d = rig.client.post(f"/api/accounts/{a['id']}/pull-rules", headers=H,
                        json={"fetch_url": True, "rules_source_url": "https://169.254.169.254/latest"}).json()
    assert any("Blocked by safety check" in m for m in d["messages"])
    assert d["rules"]["sync_status"] == "catalog_matched"


def test_portal_sync_request_and_sync(rig):
    a = _add(rig, "MyFundedFutures", "Builder 50K")
    aid = a["id"]
    assert rig.client.post(f"/api/accounts/{aid}/request-portal-sync", json={}).status_code == 401
    assert rig.client.post(f"/api/accounts/{aid}/sync-rules", json={}).status_code == 401
    assert rig.client.get("/api/rules/pending-portal-syncs").status_code == 401
    r = rig.client.post(f"/api/accounts/{aid}/request-portal-sync", headers=H,
                        json={"portal_url": "https://myfundedfutures.com/portal", "account_number": "MFFU-001"})
    assert r.status_code == 200 and r.json()["rules"]["sync_status"] == "portal_sync_requested"
    assert "Vault" in r.json()["message"]
    pend = rig.client.get("/api/rules/pending-portal-syncs", headers=H).json()["pending"]
    assert pend[0]["account_id"] == aid and pend[0]["account_number"] == "MFFU-001"
    # passwords are refused
    assert rig.client.post(f"/api/accounts/{aid}/request-portal-sync", headers=H, json={"password": "x"}).status_code == 422
    assert rig.client.post(f"/api/accounts/{aid}/sync-rules", headers=H, json={"portal_password": "x"}).status_code == 422
    s = rig.client.post(f"/api/accounts/{aid}/sync-rules", headers=H, json={
        "phase": "Funded", "profit_target": 0, "max_drawdown": 2000, "drawdown_type": "EOD Trailing",
        "daily_loss_limit": 1000, "consistency_rule": "50% funded", "portal_balance": 51234.5,
        "portal_drawdown_floor": 50000, "raw_restrictions_notes": "Pulled from portal"})
    assert s.status_code == 200
    rules = s.json()["rules"]
    assert rules["sync_status"] == "portal_synced" and rules["phase"] == "Funded" and rules["portal_balance"] == 51234.5
    assert rules["last_synced_at"]
    # later catalog pull must not downgrade portal-synced status
    d = rig.client.post(f"/api/accounts/{aid}/pull-rules", headers=H, json={}).json()
    assert d["rules"]["sync_status"] == "portal_synced"
    assert rig.client.get("/api/rules/pending-portal-syncs", headers=H).json()["pending"] == []


def test_dashboard_html_has_new_modules(rig):
    html = rig.client.get("/").text
    for s in ("Tradovate Connection Module", "Multi-Account Trade Copier", "Built-In Engine Copier ($0/mo)",
              "Tradovate Group Trade (Free, Same Login)", "Tradesyncer (Optional Paid Copier)",
              "Rules &amp; Restrictions", "Request Portal Sync", "private Grok Bot Vault"):
        assert s in html
    assert 'type="password" id="tv' not in html
