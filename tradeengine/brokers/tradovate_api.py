"""Direct Tradovate REST API adapter - STUB for when Tuan has an API key.

Tradovate API access requires a live funded account (>= $1,000) plus the API add-on; keys can then target the
DEMO environment. This stub only allows the demo base URL and never live.
  POST {base}/auth/accesstokenrequest  {name,password,appId,appVersion,cid,sec,deviceId}
  POST {base}/order/placeOSO           market entry + OCO bracket (stop + limit)
  POST {base}/order/liquidateposition  {accountId, contractId, admin:false}
"""
from .base import Broker, BracketOrder, BrokerResult

DEMO_BASE = "https://demo.tradovateapi.com/v1"


class TradovateAPIBroker(Broker):
    name = "tradovate_api"
    routes_externally = True

    def __init__(self, base_url=DEMO_BASE, account_spec=None, account_id=None):
        if "demo.tradovateapi.com" not in base_url:
            raise ValueError("Only the Tradovate DEMO API is permitted by this engine.")
        self.base, self.account_spec, self.account_id = base_url, account_spec, account_id

    def oso_payload(self, o: BracketOrder, contract_symbol: str) -> dict:
        exit_side = "Sell" if o.side == "buy" else "Buy"
        p = {"accountSpec": self.account_spec, "accountId": self.account_id, "action": "Buy" if o.side == "buy" else "Sell",
             "symbol": contract_symbol, "orderQty": o.qty, "orderType": "Market", "isAutomated": True}
        if o.stop:
            p["bracket1"] = {"action": exit_side, "orderType": "Stop", "stopPrice": o.stop}
        if o.target:
            p["bracket2"] = {"action": exit_side, "orderType": "Limit", "price": o.target}
        return p

    async def place_bracket(self, order):
        raise NotImplementedError("Tradovate direct API adapter is a stub (no API key yet).")

    async def close_position(self, symbol, qty, direction, price, reason):
        raise NotImplementedError("Tradovate direct API adapter is a stub (no API key yet).")
