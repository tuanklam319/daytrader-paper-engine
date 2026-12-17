"""CrossTrade bridge adapter (PRIMARY). Engine -> CrossTrade webhook -> Tradovate account linked via OAuth ("Link Demo").

Format from CrossTrade's public docs (crosstrade.io/docs: "JSON Webhook Format", "Webhook Trading",
"Order Types and Exits on Tradovate"), checked 2026-12-16:
  POST https://app.crosstrade.io/v1/send/{uid}/{channel}   (copy the full URL from My Account)
  One FLAT JSON object, CrossTrade field names, secret in the body as "key" (no auth header needed).
  place:          key, command=place, account, instrument, action=buy|sell, qty, order_type=market, tif,
                  take_profit / stop_loss  (a bare number = ABSOLUTE price -> Tradovate-native OSO bracket),
                  destination=tradovate
  closeposition:  key, command=closeposition, account, instrument, destination=tradovate
                  (on Tradovate a full closeposition uses the liquidate endpoint, which also cancels that
                   contract's working orders)
No null values, nested objects, arrays, empty strings, or ';' / '=' inside values.
"""
from .base import Broker, BracketOrder, BrokerResult

import httpx

DEFAULT_INSTRUMENTS = {"MES": "MES1!", "MNQ": "MNQ1!"}


def _px(v: float) -> str:
    return f"{v:.2f}"


class CrossTradeBroker(Broker):
    name = "crosstrade"
    routes_externally = True

    def __init__(self, url, key, account, dry_run=False, instruments=None, flatten_first=False, transport=None):
        self.url, self.key, self.account, self.dry_run = url, key, account, dry_run
        self.instruments = {**DEFAULT_INSTRUMENTS, **(instruments or {})}
        self.flatten_first = flatten_first
        self.client = httpx.AsyncClient(timeout=6, transport=transport)
        self.sent = []

    def entry_payload(self, o: BracketOrder) -> dict:
        p = {"key": self.key, "command": "place", "account": self.account,
             "instrument": self.instruments.get(o.symbol, o.symbol), "action": o.side, "qty": int(o.qty),
             "order_type": "market", "tif": "day", "destination": "tradovate"}
        if o.target:
            p["take_profit"] = _px(o.target)
        if o.stop:
            p["stop_loss"] = _px(o.stop)
        if self.flatten_first:
            p["flatten_first"] = True
        return p

    def close_payload(self, symbol: str) -> dict:
        return {"key": self.key, "command": "closeposition", "account": self.account,
                "instrument": self.instruments.get(symbol, symbol), "destination": "tradovate"}

    async def _send(self, payload) -> BrokerResult:
        for k, v in payload.items():
            if v is None or v == "" or (isinstance(v, str) and (";" in v or "=" in v)):
                return BrokerResult(False, None, {"error": f"invalid CrossTrade field {k}"})
        red = {**payload, "key": "***"}
        self.sent.append(red)
        if self.dry_run:
            return BrokerResult(True, "XT-DRYRUN", {"payload": red, "dry_run": True})
        try:
            r = await self.client.post(self.url, json=payload)
            return BrokerResult(200 <= r.status_code < 300, None, {"status": r.status_code, "body": r.text[:500], "payload": red})
        except Exception as e:
            return BrokerResult(False, None, {"error": f"{type(e).__name__}: {e}", "payload": red})

    async def place_bracket(self, order: BracketOrder) -> BrokerResult:
        return await self._send(self.entry_payload(order))

    async def close_position(self, symbol, qty, direction, price, reason) -> BrokerResult:
        return await self._send(self.close_payload(symbol))
