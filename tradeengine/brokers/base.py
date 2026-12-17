from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class BracketOrder:
    symbol: str          # MES / MNQ
    side: str            # "buy" or "sell"
    qty: int
    entry_price: float   # reference price (market order)
    stop: float | None
    target: float | None
    strategy_id: str
    client_id: str


@dataclass
class BrokerResult:
    ok: bool
    ref: str | None = None
    detail: dict = field(default_factory=dict)


class Broker(ABC):
    name = "base"
    routes_externally = False   # True when orders leave this box (bridge / API)

    @abstractmethod
    async def place_bracket(self, order: BracketOrder) -> BrokerResult: ...

    @abstractmethod
    async def close_position(self, symbol: str, qty: int, direction: int, price: float | None, reason: str) -> BrokerResult: ...

    async def flatten_all(self, positions: list[tuple[str, int, int]], reason: str) -> list[BrokerResult]:
        return [await self.close_position(sym, qty, d, None, reason) for sym, qty, d in positions]

    def describe(self) -> dict:
        return {"name": self.name, "routes_externally": self.routes_externally}
