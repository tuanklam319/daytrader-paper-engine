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


# ---------------------------------------------------------------- connection modules (non-secret metadata only)
from urllib.parse import urlparse as _urlparse

_SECRET_WORDS = ("password", "passwd", "secret", "token", "api_key", "apikey", "sec=")


def _no_secret_keys(d):
    if isinstance(d, dict):
        for k in d:
            kl = str(k).lower()
            if any(w in kl for w in _SECRET_WORDS):
                raise ValueError(f"field '{k}' is not allowed: secrets must be set as Render environment variables, never saved here")
    return d


def _https_or_empty(v, hosts=None):
    v = (v or "").strip()
    if not v:
        return ""
    u = _urlparse(v)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password or u.query:
        raise ValueError("must be a plain https:// URL without credentials or query parameters")
    if hosts and not any(host == h or host.endswith("." + h) for h in hosts):
        raise ValueError("URL host not allowed: " + ", ".join(hosts))
    return v


class TradovateConnectionSave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, max_length=80)
    connection_method: Literal["tradovate_api", "crosstrade_webhook"] | None = None
    environment: Literal["demo", "live"] | None = None
    username: str | None = Field(default=None, max_length=80)
    app_id: str | None = Field(default=None, max_length=80)
    app_version: str | None = Field(default=None, max_length=20)
    cid: str | None = Field(default=None, max_length=20, pattern=r"^\d*$")
    device_id: str | None = Field(default=None, max_length=80)
    account_id: str | None = Field(default=None, max_length=40)
    account_spec: str | None = Field(default=None, max_length=80)
    crosstrade_webhook_url: str | None = Field(default=None, max_length=300)

    @model_validator(mode="before")
    @classmethod
    def _secrets(cls, d):
        return _no_secret_keys(d)

    @field_validator("crosstrade_webhook_url")
    @classmethod
    def _ct(cls, v):
        return None if v is None else _https_or_empty(v, hosts=("crosstrade.io",))


class TSGroupCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    copier_provider: Literal["builtin_engine", "tradovate_group", "tradesyncer"] = "builtin_engine"
    lead_account_id: int | None = None
    lead_label: str = Field(default="", max_length=120)
    cockpit_url: str = Field(default="", max_length=300)
    copy_mode: Literal["exact_1x", "multiplier", "fixed_contracts"] = "exact_1x"
    sync_daily_stop: bool = True
    auto_flatten_followers: bool = True
    status: Literal["planned", "ready", "active_paper", "paused"] = "planned"
    notes: str = Field(default="", max_length=500)

    @field_validator("cockpit_url")
    @classmethod
    def _url(cls, v):
        return _https_or_empty(v)


class TSGroupUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    copier_provider: Literal["builtin_engine", "tradovate_group", "tradesyncer"] | None = None
    lead_account_id: int | None = None
    lead_label: str | None = Field(default=None, max_length=120)
    cockpit_url: str | None = Field(default=None, max_length=300)
    copy_mode: Literal["exact_1x", "multiplier", "fixed_contracts"] | None = None
    sync_daily_stop: bool | None = None
    auto_flatten_followers: bool | None = None
    status: Literal["planned", "ready", "active_paper", "paused"] | None = None
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("cockpit_url")
    @classmethod
    def _url(cls, v):
        return None if v is None else _https_or_empty(v)


class TSFollowerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_id: int
    prop_account_id: int | None = None
    firm_name: str = Field(default="", max_length=80)
    account_label: str = Field(min_length=1, max_length=80)
    tradovate_account_spec: str = Field(default="", max_length=80)
    contract_multiplier: float = Field(default=1.0, gt=0, le=20)
    max_contracts: int = Field(default=3, ge=1, le=50)
    enabled: bool = True
    status: Literal["planned", "linked", "paused"] = "planned"


class TSFollowerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_id: int | None = None
    prop_account_id: int | None = None
    firm_name: str | None = Field(default=None, max_length=80)
    account_label: str | None = Field(default=None, min_length=1, max_length=80)
    tradovate_account_spec: str | None = Field(default=None, max_length=80)
    contract_multiplier: float | None = Field(default=None, gt=0, le=20)
    max_contracts: int | None = Field(default=None, ge=1, le=50)
    enabled: bool | None = None
    status: Literal["planned", "linked", "paused"] | None = None


class RulesPullRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalog_key: str | None = Field(default=None, max_length=60)
    rules_source_url: str | None = Field(default=None, max_length=400)
    fetch_url: bool = False

    @field_validator("rules_source_url")
    @classmethod
    def _u(cls, v):
        return None if v is None else _https_or_empty(v)


class RulesPortalSync(BaseModel):
    """Exact live rules pushed by Day Trader after reading the authenticated portal. No credentials accepted."""
    model_config = ConfigDict(extra="forbid")
    phase: Literal["Evaluation", "Funded", "Live"] | None = None
    account_size: float | None = Field(default=None, gt=0)
    profit_target: float | None = Field(default=None, ge=0)
    max_drawdown: float | None = Field(default=None, ge=0)
    drawdown_type: Literal["EOD Trailing", "Intraday Trailing", "Static", ""] | None = None
    daily_loss_limit: float | None = Field(default=None, ge=0)
    max_contracts_micro: int | None = Field(default=None, ge=0)
    max_contracts_mini: int | None = Field(default=None, ge=0)
    consistency_rule: str | None = Field(default=None, max_length=300)
    min_trading_days: str | None = Field(default=None, max_length=60)
    news_trading_rule: str | None = Field(default=None, max_length=300)
    overnight_holding_rule: str | None = Field(default=None, max_length=300)
    automation_copy_rule: str | None = Field(default=None, max_length=300)
    payout_rules: str | None = Field(default=None, max_length=500)
    portal_url: str | None = Field(default=None, max_length=400)
    rules_source_url: str | None = Field(default=None, max_length=400)
    raw_restrictions_notes: str | None = Field(default=None, max_length=2000)
    portal_account_number: str | None = Field(default=None, max_length=80)
    portal_balance: float | None = None
    portal_drawdown_floor: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _secrets(cls, d):
        return _no_secret_keys(d)

    @field_validator("portal_url", "rules_source_url")
    @classmethod
    def _u(cls, v):
        return None if v is None else _https_or_empty(v)


class PortalSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    portal_url: str = Field(default="", max_length=400)
    account_number: str = Field(default="", max_length=80)

    @model_validator(mode="before")
    @classmethod
    def _secrets(cls, d):
        return _no_secret_keys(d)

    @field_validator("portal_url")
    @classmethod
    def _u(cls, v):
        return _https_or_empty(v)
