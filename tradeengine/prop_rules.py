"""Prop firm rules & restrictions rulebook catalog + safe public-page rule pull.

Catalog values come from public rule summaries checked in December 2026 (sources listed per entry).
Prop firms change rules often, so every entry carries its source and a note to confirm on the firm's
own rules page or via a portal sync. Unknown values are left blank instead of guessed.

No credentials are used or stored here. Portal logins stay in Tuan's private vault.
"""
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx

CATALOG_CHECKED = "2026-12"


def _e(key, firm, plan, size, phase="Evaluation", **kw):
    base = {
        "key": key, "firm": firm, "plan": plan, "phase": phase, "account_size": float(size),
        "profit_target": None, "max_drawdown": None, "drawdown_type": "", "daily_loss_limit": None,
        "max_contracts_micro": None, "max_contracts_mini": None, "consistency_rule": "",
        "min_trading_days": "", "news_trading_rule": "", "overnight_holding_rule": "",
        "automation_copy_rule": "", "payout_rules": "", "rules_source_url": "", "catalog_notes": "",
    }
    base.update(kw)
    return base


MFFU = "https://www.myfundedfutures.com/"
FN = "https://fundednext.com/futures"
LUCID = "https://lucidtrading.com/"
TOPSTEP = "https://www.topstep.com/"
APEX = "https://apextraderfunding.com/"
TPT = "https://takeprofittrader.com/"

CATALOG = [
    # ---- MyFundedFutures Builder
    *[_e(f"mffu_builder_{s // 1000}k", "MyFundedFutures", "Builder", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=sp,
         consistency_rule="Eval: none (can pass in one day). Funded: 50% per payout cycle",
         min_trading_days="1", news_trading_rule="Allowed on Builder",
         overnight_holding_rule="Not allowed - positions auto-closed 4:10 PM ET",
         automation_copy_rule="Automation allowed if it doesn't exploit sim fills; HFT and copying between traders prohibited",
         payout_rules="Funded: every 48 hours, 80% split, 2 qualifying days per cycle, after buffer",
         rules_source_url=MFFU,
         catalog_notes=f"Daily loss limit shown is the ${sp:,.0f} daily soft pause (ends the session, not a breach)."
                       + (" 50K max loss can be $1,500 as a checkout add-on." if s == 50000 else ""))
      for s, t, dd, sp in ((25000, 1500, 1000, 600), (50000, 3000, 2000, 1000),
                           (100000, 6000, 3000, 1750), (150000, 9000, 4500, 2500))],
    # ---- MyFundedFutures Pro
    *[_e(f"mffu_pro_{s // 1000}k", "MyFundedFutures", "Pro", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=0,
         consistency_rule="Eval: 50%. Funded: none", min_trading_days="2",
         news_trading_rule="Funded Pro: Tier 1 news not allowed",
         overnight_holding_rule="Not allowed - positions auto-closed 4:10 PM ET",
         payout_rules="Funded: 14-day payout cycle, from $1,000", rules_source_url=MFFU)
      for s, t, dd in ((50000, 3000, 2000), (100000, 6000, 3000), (150000, 9000, 4500))],
    # ---- FundedNext Futures Flex / Rapid
    *[_e(f"fundednext_flex_{s // 1000}k", "FundedNext Futures", "Flex", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=0,
         max_contracts_micro=mc, consistency_rule="Eval: 40%. Funded: none",
         min_trading_days="3" if s == 50000 else "",
         news_trading_rule="Allowed", automation_copy_rule="Bots and copy trading allowed",
         overnight_holding_rule="Not allowed",
         payout_rules="First payout after 5 trading days, 95% split", rules_source_url=FN,
         catalog_notes="Drawdown is end-of-day trailing, then static once it locks." +
                       (" 50K: best day capped around $1,000 by the 40% rule." if s == 50000 else ""))
      for s, t, dd, mc in ((50000, 2500, 1500, 30), (100000, 5000, 2500, 50), (150000, 8000, 4000, 80))],
    *[_e(f"fundednext_rapid_pro_{s // 1000}k", "FundedNext Futures", "Rapid Pro", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=0,
         max_contracts_micro=mc, consistency_rule="Eval: none. Funded payouts: 40%", rules_source_url=FN,
         catalog_notes="Optional daily loss limit add-on available.")
      for s, t, dd, mc in ((50000, 3000, 2000, 40), (100000, 5000, 2500, 60))],
    *[_e(f"fundednext_rapid_daily_{s // 1000}k", "FundedNext Futures", "Rapid Daily", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=dl,
         max_contracts_micro=mc, consistency_rule="None", rules_source_url=FN)
      for s, t, dd, dl, mc in ((50000, 3000, 2000, 1000, 40), (100000, 5000, 2500, 1250, 60))],
    # ---- Lucid Trading LucidFlex
    *[_e(f"lucid_flex_{s // 1000}k", "Lucid Trading", "LucidFlex", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing", daily_loss_limit=0,
         max_contracts_micro=mi * 10, max_contracts_mini=mi,
         consistency_rule="Eval: 40% (50% paid add-on). Funded: none", min_trading_days="None",
         news_trading_rule="Allowed", automation_copy_rule="Bots and trade copiers allowed; HFT/microscalping prohibited",
         overnight_holding_rule="Not allowed - auto-closed 4:45 PM ET",
         payout_rules="After 5 days of $150+ profit; 90% split" +
                      ("; min $500, max 50% of profit up to $2,000 per request; 5 payouts then live review" if s == 50000 else ""),
         rules_source_url=LUCID, catalog_notes="Floor locks at starting balance + $100.")
      for s, t, dd, mi in ((50000, 3000, 2000, 4), (100000, 6000, 3000, 6), (150000, 9000, 4500, 10))],
    # ---- Topstep Trading Combine
    *[_e(f"topstep_{s // 1000}k", "Topstep", "Trading Combine", s,
         profit_target=t, max_drawdown=dd, drawdown_type="EOD Trailing",
         max_contracts_micro=mi * 10, max_contracts_mini=mi,
         consistency_rule="55% consistency target", min_trading_days="2", rules_source_url=TOPSTEP,
         catalog_notes="Maximum Loss Limit trails end-of-day highs, checked in real time, locks at starting balance.")
      for s, t, dd, mi in ((50000, 3000, 2000, 5), (100000, 6000, 3000, 10), (150000, 9000, 4500, 15))],
    # ---- Apex Trader Funding (EOD plan)
    *[_e(f"apex_eod_{s // 1000}k", "Apex Trader Funding", "EOD Trailing", s,
         profit_target=3000 if s == 50000 else None, max_drawdown=dd,
         drawdown_type="EOD Trailing", daily_loss_limit=1000 if s == 50000 else None,
         max_contracts_mini=6 if s == 50000 else None,
         consistency_rule="Eval: none. Funded: best day under 50% of profit since last payout",
         news_trading_rule="Allowed within a normal strategy; straddling news prohibited",
         automation_copy_rule="Automation/algos not allowed; copying other traders prohibited",
         overnight_holding_rule="Not allowed - flat before market close",
         payout_rules="After 5 qualifying days; 100% of approved sim payouts" if s == 50000 else "",
         rules_source_url=APEX,
         catalog_notes="Apex also sells an Intraday Trailing plan (no daily loss limit). Confirm which plan you bought.")
      for s, dd in ((50000, 2000), (100000, 3000))],
    # ---- Take Profit Trader Test
    _e("tpt_50k", "Take Profit Trader", "Test", 50000,
       profit_target=3000, max_drawdown=2000, drawdown_type="EOD Trailing", daily_loss_limit=0,
       max_contracts_micro=60, max_contracts_mini=6,
       consistency_rule="50% to pass (going over raises the target, no fail)",
       overnight_holding_rule="Not allowed", rules_source_url=TPT,
       catalog_notes="Funded PRO uses intraday trailing drawdown."),
]

RULE_FIELDS = ("phase", "account_size", "profit_target", "max_drawdown", "drawdown_type", "daily_loss_limit",
               "max_contracts_micro", "max_contracts_mini", "consistency_rule", "min_trading_days",
               "news_trading_rule", "overnight_holding_rule", "automation_copy_rule", "payout_rules",
               "portal_url", "rules_source_url", "sync_status", "last_synced_at", "raw_restrictions_notes")


def catalog_list() -> list[dict]:
    return [dict(c, catalog_checked=CATALOG_CHECKED) for c in CATALOG]


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


FIRM_ALIASES = {
    "myfundedfutures": ("myfundedfutures", "mffu", "mff"),
    "fundednextfutures": ("fundednext",),
    "lucidtrading": ("lucid",),
    "topstep": ("topstep",),
    "apextraderfunding": ("apex",),
    "takeprofittrader": ("takeprofit", "tpt"),
}


def match_catalog(firm_name: str, account_label: str = "", account_size: float | None = None) -> dict | None:
    firm_n = _norm(firm_name)
    label_n = _norm(account_label)
    firm_key = None
    for key, aliases in FIRM_ALIASES.items():
        if any(a in firm_n or a in label_n for a in aliases):
            firm_key = key
            break
    if not firm_key:
        return None
    cands = [c for c in CATALOG if _norm(c["firm"]) == firm_key]
    text = firm_n + label_n
    plan_hits = [c for c in cands if _norm(c["plan"]) and _norm(c["plan"]) in text]
    pool = plan_hits or cands
    size = None
    m = re.search(r"(25|50|100|150)k", text)
    if m:
        size = float(m.group(1)) * 1000
    elif account_size:
        size = float(account_size)
    if size:
        sized = [c for c in pool if c["account_size"] == size]
        if sized:
            pool = sized
    if len({c["plan"] for c in pool}) > 1 and not plan_hits:
        return None  # ambiguous plan: don't guess
    return dict(pool[0]) if pool else None


# ------------------------------------------------------------------ SSRF-safe public fetch
MAX_BYTES = 600_000
TIMEOUT = 8.0


class UnsafeURL(ValueError):
    pass


def check_public_https(url: str, resolver=socket.getaddrinfo) -> str:
    url = (url or "").strip()
    try:
        u = urlparse(url)
        port = u.port
    except ValueError:
        raise UnsafeURL("URL is malformed")
    if u.scheme != "https":
        raise UnsafeURL("Only public https:// URLs are allowed")
    if u.username or u.password:
        raise UnsafeURL("URLs with embedded credentials are not allowed")
    host = (u.hostname or "").lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise UnsafeURL("Local or internal hosts are not allowed")
    if port not in (None, 443):
        raise UnsafeURL("Only the standard HTTPS port (443) is allowed")
    try:
        infos = resolver(host, 443)
    except Exception:
        raise UnsafeURL("Host could not be resolved")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
                or ip.is_unspecified or not ip.is_global):
            raise UnsafeURL("Host resolves to a private or non-public address")
    return url


def html_to_text(html: str) -> str:
    import html as _h
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", _h.unescape(text)).strip()


TOPICS = {
    "profit_target": r"profit target",
    "max_drawdown": r"(max(imum)? (loss|drawdown)|drawdown|trailing)",
    "daily_loss_limit": r"daily loss",
    "consistency_rule": r"consistency",
    "max_contracts": r"(max(imum)? (contracts|position)|contract limit)",
    "news_trading_rule": r"news",
    "overnight_holding_rule": r"(overnight|weekend|market close)",
    "payout_rules": r"payout",
}


def extract_snippets(text: str) -> dict:
    out = {}
    sentences = re.split(r"(?<=[.!?])\s+|\s[|•]\s", text)
    for topic, pat in TOPICS.items():
        hits = []
        for s in sentences:
            if re.search(pat, s, re.I) and re.search(r"\$\s?\d|\d+\s?%|\d+ ?(contracts?|micros?|minis?|days?|PM|ET)", s, re.I):
                s = s.strip()[:260]
                if s not in hits:
                    hits.append(s)
            if len(hits) >= 3:
                break
        if hits:
            out[topic] = hits
    return out


async def fetch_public_rules(url: str, transport=None, resolver=socket.getaddrinfo) -> dict:
    """Fetch a public rules page safely. Returns {ok, url, message, snippets}."""
    current = url
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport, follow_redirects=False,
                                     headers={"User-Agent": "DayTraderPaperEngine/1.0 (rules check)"}) as client:
            for _ in range(4):
                check_public_https(current, resolver)
                async with client.stream("GET", current) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("location")
                        if not loc:
                            return {"ok": False, "url": current, "message": "Redirect without location", "snippets": {}}
                        current = urljoin(current, loc)
                        continue
                    if r.status_code != 200:
                        return {"ok": False, "url": current, "message": f"Page returned HTTP {r.status_code}", "snippets": {}}
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_BYTES:
                            break
                    text = html_to_text(bytes(buf[:MAX_BYTES]).decode(r.encoding or "utf-8", "replace"))
                    snips = extract_snippets(text)
                    return {"ok": True, "url": current, "snippets": snips,
                            "message": f"Fetched public page; found rule snippets for {len(snips)} topic(s)."}
            return {"ok": False, "url": current, "message": "Too many redirects", "snippets": {}}
    except UnsafeURL as e:
        return {"ok": False, "url": current, "message": f"Blocked by safety check: {e}", "snippets": {}, "blocked": True}
    except httpx.HTTPError as e:
        return {"ok": False, "url": current, "message": f"Could not fetch page ({type(e).__name__})", "snippets": {}}
