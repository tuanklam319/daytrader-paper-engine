"""Tradovate connection module (connection testing + account discovery only).

This module NEVER places orders. It only authenticates and lists accounts so Tuan can verify the
connection from the dashboard. Order routing stays locked to the paper simulator.

Security: passwords, API secrets and access tokens are read from environment variables at call time
and are never written to SQLite, logs, or API responses.
"""
import os
import uuid
from urllib.parse import urlparse

import httpx

BASE_URLS = {
    "demo": "https://demo.tradovateapi.com/v1",
    "live": "https://live.tradovateapi.com/v1",
}

# env var -> (required for direct API test, secret?)
ENV_VARS = {
    "TRADOVATE_USERNAME": (False, False),   # optional override of the saved non-secret username
    "TRADOVATE_PASSWORD": (True, True),
    "TRADOVATE_APP_ID": (False, False),
    "TRADOVATE_CID": (True, False),
    "TRADOVATE_SECRET": (True, True),
    "CROSSTRADE_API_KEY": (False, True),
}


def live_execution_allowed() -> bool:
    return os.environ.get("ALLOW_LIVE_EXECUTION", "false").strip().lower() in ("1", "true", "yes")


def env_flags() -> dict:
    return {k: bool(os.environ.get(k, "").strip()) for k in ENV_VARS}


def _secret_values() -> list[str]:
    vals = []
    for k, (_, secret) in ENV_VARS.items():
        v = os.environ.get(k, "")
        if secret and len(v) >= 4:
            vals.append(v)
    for k in ("WEBHOOK_SECRET", "ADMIN_TOKEN"):
        v = os.environ.get(k, "")
        if len(v) >= 4:
            vals.append(v)
    return vals


def scrub(text: str) -> str:
    text = str(text or "")
    for v in _secret_values():
        text = text.replace(v, "[redacted]")
    return text[:400]


def valid_crosstrade_url(url: str) -> bool:
    if not url:
        return True
    try:
        u = urlparse(url)
    except Exception:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host == "crosstrade.io" or host.endswith(".crosstrade.io"))


def public_view(cfg: dict) -> dict:
    """Sanitized, non-secret view of the saved connection config + server env flags."""
    flags = env_flags()
    live_ok = live_execution_allowed()
    status = cfg.get("status") or "not_connected"
    env = cfg.get("environment") or "demo"
    if env == "live" and not live_ok:
        pill = "Live Locked"
    elif status == "connected":
        pill = "Demo Connected" if env == "demo" else "Live Connected (orders still paper-only)"
    elif status == "failed":
        pill = "Connection Failed"
    else:
        pill = "Not Connected · Ready"
    method = cfg.get("connection_method") or "tradovate_api"
    if method == "crosstrade_webhook":
        missing = [k for k in ("CROSSTRADE_API_KEY",) if not flags[k]]
    else:
        missing = [k for k in ("TRADOVATE_PASSWORD", "TRADOVATE_CID", "TRADOVATE_SECRET") if not flags[k]]
        if not (flags["TRADOVATE_USERNAME"] or (cfg.get("username") or "").strip()):
            missing.insert(0, "TRADOVATE_USERNAME")
    return {
        "label": cfg.get("label") or "Tradovate",
        "connection_method": method,
        "environment": env,
        "username": cfg.get("username") or os.environ.get("TRADOVATE_USERNAME", ""),
        "app_id": cfg.get("app_id") or "",
        "app_version": cfg.get("app_version") or "1.0",
        "cid": cfg.get("cid") or "",
        "device_id": cfg.get("device_id") or "",
        "account_id": cfg.get("account_id") or "",
        "account_spec": cfg.get("account_spec") or "",
        "crosstrade_webhook_url": cfg.get("crosstrade_webhook_url") or "",
        "status": status,
        "status_pill": pill,
        "last_tested_at": cfg.get("last_tested_at") or "",
        "last_test_message": scrub(cfg.get("last_test_message") or ""),
        "discovered_accounts": cfg.get("discovered_accounts") or [],
        "updated_at": cfg.get("updated_at") or "",
        "env_configured": flags,
        "missing_env": missing,
        "allow_live_execution": live_ok,
        "order_routing": "paper_only",
        "paper_only": True,
    }


async def test_connection(cfg: dict, transport=None) -> dict:
    """Returns {ok, status, environment_used, message, accounts, missing_env}. Never returns secrets/tokens."""
    method = cfg.get("connection_method") or "tradovate_api"
    env = cfg.get("environment") or "demo"
    flags = env_flags()

    if method == "crosstrade_webhook":
        url = (cfg.get("crosstrade_webhook_url") or "").strip()
        missing = [] if flags["CROSSTRADE_API_KEY"] else ["CROSSTRADE_API_KEY"]
        if not url:
            return {"ok": False, "status": "not_connected", "environment_used": None, "accounts": [],
                    "missing_env": missing,
                    "message": "Add the CrossTrade webhook URL (non-secret) and save before testing."}
        if not valid_crosstrade_url(url):
            return {"ok": False, "status": "failed", "environment_used": None, "accounts": [], "missing_env": missing,
                    "message": "CrossTrade webhook URL must be an https:// URL on crosstrade.io."}
        if missing:
            return {"ok": False, "status": "not_connected", "environment_used": None, "accounts": [],
                    "missing_env": missing,
                    "message": "CrossTrade URL saved. Add CROSSTRADE_API_KEY in Render → Environment to finish setup."}
        return {"ok": True, "status": "configured", "environment_used": None, "accounts": [], "missing_env": [],
                "message": "CrossTrade bridge settings are saved and CROSSTRADE_API_KEY is set. "
                           "No test order was sent — order routing stays paper-only."}

    # Direct Tradovate API
    use_env = env
    locked_note = ""
    if env == "live" and not live_execution_allowed():
        use_env = "demo"
        locked_note = " Live environment is locked (ALLOW_LIVE_EXECUTION is not true), so the Demo API was tested instead."

    username = os.environ.get("TRADOVATE_USERNAME", "").strip() or (cfg.get("username") or "").strip()
    missing = []
    if not username:
        missing.append("TRADOVATE_USERNAME")
    for k in ("TRADOVATE_PASSWORD", "TRADOVATE_CID", "TRADOVATE_SECRET"):
        if not flags[k]:
            missing.append(k)
    if missing:
        return {"ok": False, "status": "not_connected", "environment_used": None, "accounts": [],
                "missing_env": missing,
                "message": "Not connected yet. Add these environment variables in Render → Environment: "
                           + ", ".join(missing) + "." + locked_note}

    cid_raw = os.environ.get("TRADOVATE_CID", "").strip() or (cfg.get("cid") or "").strip()
    try:
        cid = int(cid_raw)
    except ValueError:
        return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                "message": "TRADOVATE_CID must be a number." + locked_note}

    base = BASE_URLS[use_env]
    payload = {
        "name": username,
        "password": os.environ["TRADOVATE_PASSWORD"],
        "appId": os.environ.get("TRADOVATE_APP_ID", "").strip() or (cfg.get("app_id") or "DayTrader"),
        "appVersion": cfg.get("app_version") or "1.0",
        "cid": cid,
        "sec": os.environ["TRADOVATE_SECRET"],
        "deviceId": (cfg.get("device_id") or "").strip() or str(uuid.uuid5(uuid.NAMESPACE_DNS, "daytrader-paper-engine")),
    }
    try:
        async with httpx.AsyncClient(timeout=12, transport=transport) as client:
            r = await client.post(f"{base}/auth/accesstokenrequest", json=payload)
            if r.status_code != 200:
                return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                        "message": f"Tradovate {use_env} login failed (HTTP {r.status_code}). Check credentials and API access." + locked_note}
            body = r.json()
            token = body.get("accessToken") if isinstance(body, dict) else None
            if not token:
                err = body.get("errorText") if isinstance(body, dict) else ""
                return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                        "message": scrub(f"Tradovate {use_env} login rejected: {err or 'no access token returned'}.") + locked_note}
            a = await client.get(f"{base}/account/list", headers={"Authorization": f"Bearer {token}"})
            if a.status_code != 200:
                return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                        "message": f"Logged in, but account list failed (HTTP {a.status_code})." + locked_note}
            raw = a.json()
    except httpx.HTTPError as e:
        return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                "message": f"Could not reach Tradovate {use_env} API ({type(e).__name__})." + locked_note}
    except ValueError:
        return {"ok": False, "status": "failed", "environment_used": use_env, "accounts": [], "missing_env": [],
                "message": f"Tradovate {use_env} API returned an unreadable response." + locked_note}

    accounts = []
    for x in raw if isinstance(raw, list) else []:
        if isinstance(x, dict):
            accounts.append({"id": x.get("id"), "name": str(x.get("name", ""))[:64],
                             "account_type": str(x.get("accountType", ""))[:32], "active": bool(x.get("active", True))})
    return {"ok": True, "status": "connected", "environment_used": use_env, "accounts": accounts, "missing_env": [],
            "message": f"Connected to Tradovate {use_env.upper()} API. Found {len(accounts)} account(s). "
                       "Order routing remains paper-only." + locked_note}
