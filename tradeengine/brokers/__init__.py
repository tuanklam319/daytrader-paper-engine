import json
import os

from .base import Broker, BracketOrder, BrokerResult
from .sim import SimBroker
from .crosstrade import CrossTradeBroker
from .pickmytrade import PickMyTradeBroker
from .traderspost import TradersPostBroker
from .tradovate_api import TradovateAPIBroker

PAPER_ACK_PHRASE = "I_CONFIRM_EVAL_OR_DEMO_ACCOUNT"


def build_broker(env=None):
    """Returns (broker, notes). Anything not fully configured falls back to SimBroker (nothing leaves the box)."""
    env = env if env is not None else os.environ
    choice = (env.get("BROKER") or "sim").strip().lower()
    notes = []
    if choice == "sim":
        return SimBroker(), notes
    if env.get("ENGINE_PAPER_ACK") != PAPER_ACK_PHRASE:
        notes.append(f"BROKER={choice} refused: ENGINE_PAPER_ACK must equal {PAPER_ACK_PHRASE} (Tuan confirms the "
                     "target Tradovate account is a prop eval or demo account, not real money). Using SimBroker.")
        return SimBroker(), notes
    allow = {a.strip() for a in (env.get("PAPER_ACCOUNT_ALLOWLIST") or "").split(",") if a.strip()}
    dry = env.get("BRIDGE_DRY_RUN") == "1"
    if choice == "crosstrade":
        url, key, acct = env.get("XT_WEBHOOK_URL"), env.get("XT_SECRET_KEY"), env.get("XT_ACCOUNT")
        if not (url and key and acct):
            notes.append("BROKER=crosstrade refused: XT_WEBHOOK_URL, XT_SECRET_KEY and XT_ACCOUNT are required. Using SimBroker.")
            return SimBroker(), notes
        if "," in acct or acct not in allow:
            notes.append("BROKER=crosstrade refused: XT_ACCOUNT must be a single account listed in PAPER_ACCOUNT_ALLOWLIST. Using SimBroker.")
            return SimBroker(), notes
        inst = json.loads(env["XT_INSTRUMENT_MAP"]) if env.get("XT_INSTRUMENT_MAP") else None
        return CrossTradeBroker(url, key, acct, dry_run=dry, instruments=inst,
                                flatten_first=env.get("XT_FLATTEN_FIRST") == "1"), notes
    if choice == "pickmytrade":
        url, token, acct = env.get("PMT_WEBHOOK_URL"), env.get("PMT_TOKEN"), env.get("PMT_ACCOUNT_ID")
        if not (url and token and acct):
            notes.append("BROKER=pickmytrade refused: PMT_WEBHOOK_URL, PMT_TOKEN and PMT_ACCOUNT_ID are required. Using SimBroker.")
            return SimBroker(), notes
        if acct not in allow:
            notes.append("BROKER=pickmytrade refused: PMT_ACCOUNT_ID is not in PAPER_ACCOUNT_ALLOWLIST. Using SimBroker.")
            return SimBroker(), notes
        return PickMyTradeBroker(url, token, acct, dry_run=dry, symbol_map=env.get("PMT_SYMBOL_MAP")), notes
    if choice == "traderspost":
        notes.append("BROKER=traderspost is a stub (payload builder only). Using SimBroker.")
        return SimBroker(), notes
    if choice == "tradovate_api":
        notes.append("BROKER=tradovate_api is a stub (needs a Tradovate API key). Using SimBroker.")
        return SimBroker(), notes
    notes.append(f"Unknown BROKER={choice}. Using SimBroker.")
    return SimBroker(), notes
