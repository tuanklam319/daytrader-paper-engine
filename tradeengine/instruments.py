import re

# CME micro equity index futures. tick = 0.25 index points for both.
INSTRUMENTS = {
    "MES": {"tick": 0.25, "point_value": 5.0, "yahoo": "MES=F"},   # $1.25 per tick
    "MNQ": {"tick": 0.25, "point_value": 2.0, "yahoo": "MNQ=F"},   # $0.50 per tick
}

# Accepts MES, MNQ, MES1!, CME_MINI:MNQ1!, MESH2027, MNQZ6, ...
_PAT = re.compile(r"^(?:[A-Z_]+:)?(MES|MNQ)(?:[12]!|[FGHJKMNQUVXZ]\d{1,4})?$")


def normalize_symbol(raw) -> str | None:
    s = str(raw or "").upper().strip().replace(" ", "")
    m = _PAT.match(s)
    return m.group(1) if m else None


def round_tick(price: float, tick: float) -> float:
    return round(round(price / tick) * tick, 6)
