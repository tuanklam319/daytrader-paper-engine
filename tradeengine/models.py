import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_NULLS = {"", "nan", "na", "none", "null", "0", "0.0"}


def _price(v):
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if s.lower() in _NULLS or "{{" in s:
            return None
        v = float(s)
    v = float(v)
    if v != v or v <= 0:  # NaN or non-positive
        return None
    return v


class Alert(BaseModel):
    """TradingView -> engine webhook payload. Unknown fields are kept but ignored."""
    model_config = ConfigDict(extra="allow")

    secret: str = Field(repr=False)
    strategy_id: str = Field(min_length=1, max_length=64)
    symbol: str
    action: Literal["entry_long", "entry_short", "exit", "flatten"]
    qty: int = Field(default=1, ge=0, le=50)
    entry: float | None = None      # signal/entry reference price (e.g. {{close}})
    stop: float | None = None
    target: float | None = None
    price: float | None = None      # optional current price, used for exits/flatten marks
    timestamp: str | None = None    # {{timenow}} (ISO-8601 UTC) or epoch seconds/ms
    alert_id: str | None = None
    comment: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_pine(cls, d):
        """Accept the JSON already emitted by /workspace/trading/pine/s*.pine f_json():
        {"strategy_id","event":"entry|exit|flatten","symbol","side":"buy|sell","qty","price","stop","target","bar_time",...}
        bar_time is the bar OPEN time, so it is not used for the staleness check."""
        if isinstance(d, dict) and "action" not in d and "event" in d:
            d = dict(d)
            ev, side = str(d.get("event", "")).lower(), str(d.get("side", "")).lower()
            if ev == "entry":
                d["action"] = "entry_long" if side == "buy" else "entry_short" if side == "sell" else ev
                d.setdefault("entry", d.get("price"))
            else:
                d["action"] = ev
        return d

    @field_validator("action", mode="before")
    @classmethod
    def _act(cls, v):
        return str(v).strip().lower()

    @field_validator("qty", mode="before")
    @classmethod
    def _qty(cls, v):
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return 1
        return int(float(v))

    @field_validator("entry", "stop", "target", "price", mode="before")
    @classmethod
    def _prices(cls, v):
        return _price(v)

    @field_validator("timestamp", mode="before")
    @classmethod
    def _ts(cls, v):
        return None if v is None else str(v)

    def alert_time(self) -> datetime | None:
        return parse_ts(self.timestamp)

    def ref_price(self) -> float | None:
        return self.entry or self.price


class PropAccountCreate(BaseModel):
    """Prop firm account metadata / connection plan (never stores secrets or enables live routing)."""
    firm_name: str = Field(min_length=1, max_length=80)
    account_label: str = Field(min_length=1, max_length=80)
    role: Literal["lead", "follower"] = "follower"
    stage: Literal["paper", "eval", "funded"] = "paper"
    bridge: Literal["sim", "crosstrade", "pickmytrade", "tradesyncer"] = "sim"
    account_size: float = Field(default=50000.0, gt=0)
    dd_limit: float = Field(default=2000.0, gt=0)
    daily_loss_limit: float = Field(default=1000.0, ge=0)
    consistency_rule: str = Field(default="", max_length=120)
    external_account_id: str = Field(default="", max_length=80)
    status: Literal["active", "planned", "paused"] = "planned"
    notes: str = Field(default="", max_length=500)


class PropAccountUpdate(BaseModel):
    firm_name: str | None = Field(default=None, min_length=1, max_length=80)
    account_label: str | None = Field(default=None, min_length=1, max_length=80)
    role: Literal["lead", "follower"] | None = None
    stage: Literal["paper", "eval", "funded"] | None = None
    bridge: Literal["sim", "crosstrade", "pickmytrade", "tradesyncer"] | None = None
    account_size: float | None = Field(default=None, gt=0)
    dd_limit: float | None = Field(default=None, gt=0)
    daily_loss_limit: float | None = Field(default=None, ge=0)
    consistency_rule: str | None = Field(default=None, max_length=120)
    external_account_id: str | None = Field(default=None, max_length=80)
    status: Literal["active", "planned", "paused"] | None = None
    notes: str | None = Field(default=None, max_length=500)


def parse_ts(s) -> datetime | None:
    if s is None:
        return None
    s = str(s).strip()
    if not s or "{{" in s:
        return None
    if re.fullmatch(r"\d{10}(\.\d+)?", s):
        return datetime.fromtimestamp(float(s), tz=timezone.utc)
    if re.fullmatch(r"\d{13}", s):
        return datetime.fromtimestamp(int(s) / 1000, tz=timezone.utc)
    s = s.replace("Z", "+00:00")
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
