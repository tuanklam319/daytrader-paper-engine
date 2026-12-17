import itertools

from .base import Broker, BracketOrder, BrokerResult


class SimBroker(Broker):
    """Dry-run broker: nothing leaves the box. Fills are modeled by the engine's fill model
    (alert price +/- slippage, Yahoo 1m bars or TradingView exit alerts for stop/target)."""
    name = "sim"
    routes_externally = False
    _ids = itertools.count(1)

    async def place_bracket(self, order: BracketOrder) -> BrokerResult:
        return BrokerResult(True, f"SIM-{next(self._ids)}", {"note": "simulated bracket"})

    async def close_position(self, symbol, qty, direction, price, reason) -> BrokerResult:
        return BrokerResult(True, f"SIM-{next(self._ids)}", {"note": f"simulated close ({reason})"})
