"""Outbound real-time paper trade alerts (entry / exit / flatten) to a signed webhook and/or Telegram.

Configured ONLY via environment variables (never committed):
    TRADE_ALERT_WEBHOOK_URL     destination webhook (Grok Bot routine "live-paper-trade-alerts")
    TRADE_ALERT_WEBHOOK_SECRET  HMAC-SHA256 signing key
    TELEGRAM_BOT_TOKEN          Telegram bot token (e.g. @daytrader0502_bot)
    TELEGRAM_CHAT_ID            Telegram chat/group id (e.g. the "Day Trade Signal" group)

Telegram is silently skipped unless BOTH TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set. Each channel is
delivered independently on its own background daemon thread, so one failing channel never affects the other.

Delivery is fire-and-forget on a daemon thread with a 5 s timeout; every exception is caught and logged as a
warning, so a slow or failing receiver can never block or break trade execution.

Signature header (Stripe-style):
    X-DayTrader-Signature: t=<unix_seconds>,v1=<hex HMAC-SHA256(secret, f"{t}." + raw_body)>
"""
import hashlib
import hmac
import json
import logging
import os
import threading
import time
import urllib.request

log = logging.getLogger("tradeengine.notifier")

SIGNATURE_HEADER = "X-DayTrader-Signature"
TIMEOUT_SEC = 5.0


def sign_payload(secret: str, raw_body: bytes, t: int | None = None) -> str:
    """Return the Stripe-style signature header value for raw_body."""
    t = int(time.time()) if t is None else int(t)
    mac = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def encode_payload(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")


def post_signed(url: str, secret: str, payload: dict, timeout: float = TIMEOUT_SEC) -> int:
    """Synchronously POST a signed JSON payload; returns the HTTP status. Raises on network errors."""
    body = encode_payload(payload)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "daytrader-paper-engine/alerts",
        SIGNATURE_HEADER: sign_payload(secret, body),
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (configured https URL)
        return resp.status


def _money(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "n/a"
    return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"


def _px(v) -> str:
    try:
        return f"{float(v):,.2f}"
    except (TypeError, ValueError):
        return "n/a"


def format_telegram_message(p: dict) -> str:
    """Plain-language [PAPER] signal text for one entry / exit / flatten payload."""
    etype = str(p.get("event_type", "")).lower()
    sym = p.get("symbol", "?")
    qty = p.get("qty", "?")
    strat = p.get("strategy_id", "?")
    when = p.get("time_et", "")
    if etype == "entry":
        side = str(p.get("side", "")).upper()
        lines = [f"[PAPER] ENTRY — {side} {sym} ({qty} ct)",
                 f"Strategy: {strat}",
                 f"Entry: {_px(p.get('entry_price'))}"]
        if p.get("stop_price") is not None:
            lines.append(f"Stop: {_px(p.get('stop_price'))}")
        if p.get("target_price") is not None:
            lines.append(f"Target: {_px(p.get('target_price'))}")
        lines.append(f"Time: {when}")
        return "\n".join(lines)
    lines = [f"[PAPER] EXIT — {sym} ({qty} ct)",
             f"Strategy: {strat}"]
    if p.get("side"):
        lines.append(f"Side: {str(p.get('side')).upper()}")
    lines.append(f"Exit: {_px(p.get('exit_price'))}")
    if p.get("exit_reason"):
        reason = str(p.get("exit_reason"))
        if etype == "flatten":
            reason = f"{reason} (flatten)"
        lines.append(f"Reason: {reason}")
    lines.append(f"P&L: {_money(p.get('net_pnl'))}")
    if p.get("paper_balance") is not None:
        lines.append(f"Balance: ${float(p['paper_balance']):,.2f}")
    lines.append(f"Time: {when}")
    return "\n".join(lines)


def post_telegram(token: str, chat_id: str, text: str, timeout: float = TIMEOUT_SEC) -> int:
    """Synchronously send a Telegram message; returns HTTP status. Raises on network errors."""
    body = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "daytrader-paper-engine/alerts"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (Telegram Bot API)
        return resp.status


class TradeAlertNotifier:
    def __init__(self, url: str | None = None, secret: str | None = None, sender=None, timeout: float = TIMEOUT_SEC,
                 telegram_token: str | None = None, telegram_chat_id: str | None = None, telegram_sender=None):
        self.url = (url or "").strip()
        self._secret = (secret or "").strip()
        self.timeout = timeout
        self._sender = sender or post_signed
        self.sent = 0
        self.failed = 0
        self._threads: list[threading.Thread] = []
        self._tg_token = (telegram_token or "").strip()
        self.telegram_chat_id = str(telegram_chat_id or "").strip()
        self._tg_sender = telegram_sender or post_telegram
        self.telegram_sent = 0
        self.telegram_failed = 0

    @classmethod
    def from_env(cls, env=None) -> "TradeAlertNotifier":
        env = os.environ if env is None else env
        return cls(env.get("TRADE_ALERT_WEBHOOK_URL"), env.get("TRADE_ALERT_WEBHOOK_SECRET"),
                   telegram_token=env.get("TELEGRAM_BOT_TOKEN"), telegram_chat_id=env.get("TELEGRAM_CHAT_ID"))

    @property
    def webhook_enabled(self) -> bool:
        return bool(self.url and self._secret)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self._tg_token and self.telegram_chat_id)

    @property
    def enabled(self) -> bool:
        return self.webhook_enabled or self.telegram_enabled

    def __repr__(self):  # never expose secrets
        return (f"TradeAlertNotifier(webhook_enabled={self.webhook_enabled}, "
                f"telegram_enabled={self.telegram_enabled})")

    def notify(self, payload: dict) -> bool:
        """Queue payload for background delivery. Never raises; returns True if a send was queued."""
        try:
            if not self.enabled:
                return False
            payload = dict(payload)
            payload.setdefault("paper_only", True)
            self._threads = [x for x in self._threads if x.is_alive()]
            if self.webhook_enabled:
                t = threading.Thread(target=self._deliver, args=(payload,), name="trade-alert", daemon=True)
                self._threads.append(t)
                t.start()
            if self.telegram_enabled:
                t = threading.Thread(target=self._deliver_telegram, args=(payload,), name="trade-alert-telegram",
                                     daemon=True)
                self._threads.append(t)
                t.start()
            return True
        except Exception as e:  # pragma: no cover - defensive
            log.warning("trade alert dispatch failed: %s", type(e).__name__)
            return False

    def _deliver(self, payload: dict):
        try:
            status = self._sender(self.url, self._secret, payload, self.timeout)
            if status is None or 200 <= int(status) < 300:
                self.sent += 1
            else:
                self.failed += 1
                log.warning("trade alert %s rejected: HTTP %s", payload.get("event_type"), status)
        except Exception as e:
            self.failed += 1
            # log only the exception type/message; never URL credentials or the secret
            log.warning("trade alert %s delivery failed: %s: %s", payload.get("event_type"), type(e).__name__, e)

    def _deliver_telegram(self, payload: dict):
        try:
            text = format_telegram_message(payload)
            status = self._tg_sender(self._tg_token, self.telegram_chat_id, text, self.timeout)
            if status is None or 200 <= int(status) < 300:
                self.telegram_sent += 1
            else:
                self.telegram_failed += 1
                log.warning("telegram alert %s rejected: HTTP %s", payload.get("event_type"), status)
        except Exception as e:
            self.telegram_failed += 1
            # never log the token, the request URL (contains the token), or the exception message (may echo the URL)
            code = getattr(e, "code", None)
            log.warning("telegram alert %s delivery failed: %s%s", payload.get("event_type"), type(e).__name__,
                        f" HTTP {code}" if code else "")

    def wait(self, timeout: float = 5.0):
        """Test helper: block until queued deliveries finish."""
        for t in list(self._threads):
            t.join(timeout)
