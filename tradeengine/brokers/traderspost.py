"""TradersPost bridge adapter - STUB (payload builder implemented, sending disabled).

Format from docs.traderspost.io "Signal Message Reference":
  POST https://webhooks.traderspost.io/trading/webhook/{uuid}/{password}
  {"ticker":"MES","action":"buy|sell|exit","quantity":1,"signalPrice":...,
   "stopLoss":{"type":"stop","stopPrice":...},"takeProfit":{"limitPrice":...}}
stopPrice / limitPrice are absolute prices. TradersPost connects to Tradovate accounts.
"""
from .base import Broker, BracketOrder, BrokerResult


class TradersPostBroker(Broker):
    name = "traderspost"
    routes_externally = True

    def __init__(self, webhook_url=None):
        self.url = webhook_url

    @staticmethod
    def entry_payload(o: BracketOrder) -> dict:
        p = {"ticker": o.symbol, "action": o.side, "quantity": o.qty, "signalPrice": o.entry_price, "orderType": "market"}
        if o.stop:
            p["stopLoss"] = {"type": "stop", "stopPrice": o.stop}
        if o.target:
            p["takeProfit"] = {"limitPrice": o.target}
        return p

    @staticmethod
    def close_payload(symbol) -> dict:
        return {"ticker": symbol, "action": "exit", "cancel": True}

    async def place_bracket(self, order):
        raise NotImplementedError("TradersPost adapter is a stub; verify payloads against current docs, then implement _send.")

    async def close_position(self, symbol, qty, direction, price, reason):
        raise NotImplementedError("TradersPost adapter is a stub.")
