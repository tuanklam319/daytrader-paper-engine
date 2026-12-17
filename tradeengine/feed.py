"""Free price source for SimBroker stop/target monitoring.

YahooFeed uses Yahoo Finance's public chart endpoint (MES=F / MNQ=F continuous front month, 1-minute bars).
Yahoo's CME futures quotes are typically DELAYED (often ~10 min); bars are evaluated by their own timestamps,
so stop/target hits are detected late but priced at the bar's levels. Not an exchange feed.
"""
import time as _time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .instruments import INSTRUMENTS


@dataclass
class Bar:
    ts: datetime  # bar start, UTC
    open: float
    high: float
    low: float
    close: float


class NullFeed:
    name = "none"

    async def bars(self, symbol):
        return []

    async def last(self, symbol):
        return None


class StaticFeed:
    """For tests: set bars/last price by hand."""
    name = "static"

    def __init__(self):
        self._bars, self._last = {}, {}

    def set_bars(self, symbol, bars):
        self._bars[symbol] = bars

    def set_last(self, symbol, price, ts):
        self._last[symbol] = (price, ts)

    async def bars(self, symbol):
        return list(self._bars.get(symbol, []))

    async def last(self, symbol):
        return self._last.get(symbol)


class YahooFeed:
    name = "yahoo"
    URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1m&range=1d&includePrePost=true"

    def __init__(self, poll_sec=5):
        self.poll_sec = poll_sec
        self.cache = {}  # symbol -> (fetched_monotonic, bars, last)
        self.last_error = None
        self.client = httpx.AsyncClient(timeout=8, headers={"User-Agent": "Mozilla/5.0 (paper-engine)"})

    async def _get(self, symbol):
        c = self.cache.get(symbol)
        if c and _time.monotonic() - c[0] < self.poll_sec:
            return c
        try:
            r = await self.client.get(self.URL.format(sym=INSTRUMENTS[symbol]["yahoo"]))
            r.raise_for_status()
            res = r.json()["chart"]["result"][0]
            meta = res["meta"]
            q = res["indicators"]["quote"][0]
            bars = []
            for i, t in enumerate(res.get("timestamp") or []):
                o, h, l, cl = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                if None in (o, h, l, cl):
                    continue
                bars.append(Bar(datetime.fromtimestamp(t, tz=timezone.utc), o, h, l, cl))
            last = None
            if meta.get("regularMarketPrice") and meta.get("regularMarketTime"):
                last = (float(meta["regularMarketPrice"]), datetime.fromtimestamp(meta["regularMarketTime"], tz=timezone.utc))
            c = (_time.monotonic(), bars, last)
            self.cache[symbol] = c
            self.last_error = None
        except Exception as e:  # keep the engine alive; report the error on /status
            self.last_error = f"{type(e).__name__}: {e}"
            if c:
                return c
            return (_time.monotonic(), [], None)
        return c

    async def bars(self, symbol):
        return (await self._get(symbol))[1]

    async def last(self, symbol):
        return (await self._get(symbol))[2]
