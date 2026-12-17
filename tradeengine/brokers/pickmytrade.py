"""PickMyTrade bridge adapter (TradingView-style JSON webhook -> PickMyTrade -> Tradovate via OAuth link).

Format from PickMyTrade's public docs ("Generate Alert - JSON Configuration for TradingView",
docs.pickmytrade.trade, updated 2026-12-16) and the "Webhook URL and Token" setup guide:
  POST https://api.pickmytrade.trade/v2/add-trade-data   (copy the exact URL from the Generate Alert screen)
  {"symbol","date","data":"buy|sell|close","quantity","price","tp","sl",... ,"token","account_id"}
tp / sl are absolute price levels. The token is a secret; account_id is the Tradovate account number.
"""
import json
from datetime import datetime, timezone

import httpx

from .base import Broker, BracketOrder, BrokerResult

DEFAULT_SYMBOLS = {"MES": "MES", "MNQ": "MNQ"}


class PickMyTradeBroker(Broker):
    name = "pickmytrade"
    routes_externally = True

    def __init__(self, url, token, account_id, dry_run=False, symbol_map=None, transport=None):
        self.url, self.token, self.account_id, self.dry_run = url, token, account_id, dry_run
        self.symbols = dict(DEFAULT_SYMBOLS)
        if symbol_map:
            self.symbols.update(json.loads(symbol_map) if isinstance(symbol_map, str) else symbol_map)
        self.client = httpx.AsyncClient(timeout=6, transport=transport)
        self.sent = []  # redacted copies, for tests / status

    def _base(self, symbol, data, qty, price):
        return {
            "symbol": self.symbols.get(symbol, symbol),
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": data,
            "quantity": qty,
            "risk_percentage": 0,
            "price": price or 0,
            "tp": 0, "percentage_tp": 0, "dollar_tp": 0,
            "sl": 0, "dollar_sl": 0, "percentage_sl": 0,
            "trail": 0, "trail_stop": 0, "trail_trigger": 0, "trail_freq": 0,
            "update_tp": False, "update_sl": False, "breakeven": 0,
            "token": self.token,
            "pyramid": False,
            "reverse_order_close": True,
            "order_type": "MKT",
            "account_id": self.account_id,
        }

    def entry_payload(self, o: BracketOrder) -> dict:
        p = self._base(o.symbol, o.side, o.qty, o.entry_price)
        p["sl"] = o.stop or 0
        p["tp"] = o.target or 0
        return p

    def close_payload(self, symbol, qty, price) -> dict:
        return self._base(symbol, "close", qty, price)

    async def _send(self, payload) -> BrokerResult:
        red = {**payload, "token": "***"}
        self.sent.append(red)
        if self.dry_run:
            return BrokerResult(True, "PMT-DRYRUN", {"payload": red, "dry_run": True})
        try:
            r = await self.client.post(self.url, json=payload)
            ok = 200 <= r.status_code < 300
            return BrokerResult(ok, None, {"status": r.status_code, "body": r.text[:500], "payload": red})
        except Exception as e:
            return BrokerResult(False, None, {"error": f"{type(e).__name__}: {e}", "payload": red})

    async def place_bracket(self, order: BracketOrder) -> BrokerResult:
        return await self._send(self.entry_payload(order))

    async def close_position(self, symbol, qty, direction, price, reason) -> BrokerResult:
        return await self._send(self.close_payload(symbol, qty, price))
