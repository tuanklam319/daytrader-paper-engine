"""Outbound real-time paper trade alerts (entry / exit / flatten) to a signed webhook.

Configured ONLY via environment variables (never committed):
    TRADE_ALERT_WEBHOOK_URL     destination webhook (Grok Bot routine "live-paper-trade-alerts")
    TRADE_ALERT_WEBHOOK_SECRET  HMAC-SHA256 signing key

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


class TradeAlertNotifier:
    def __init__(self, url: str | None = None, secret: str | None = None, sender=None, timeout: float = TIMEOUT_SEC):
        self.url = (url or "").strip()
        self._secret = (secret or "").strip()
        self.timeout = timeout
        self._sender = sender or post_signed
        self.sent = 0
        self.failed = 0
        self._threads: list[threading.Thread] = []

    @classmethod
    def from_env(cls, env=None) -> "TradeAlertNotifier":
        env = os.environ if env is None else env
        return cls(env.get("TRADE_ALERT_WEBHOOK_URL"), env.get("TRADE_ALERT_WEBHOOK_SECRET"))

    @property
    def enabled(self) -> bool:
        return bool(self.url and self._secret)

    def __repr__(self):  # never expose the secret
        return f"TradeAlertNotifier(enabled={self.enabled})"

    def notify(self, payload: dict) -> bool:
        """Queue payload for background delivery. Never raises; returns True if a send was queued."""
        try:
            if not self.enabled:
                return False
            payload = dict(payload)
            payload.setdefault("paper_only", True)
            t = threading.Thread(target=self._deliver, args=(payload,), name="trade-alert", daemon=True)
            self._threads = [x for x in self._threads if x.is_alive()]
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

    def wait(self, timeout: float = 5.0):
        """Test helper: block until queued deliveries finish."""
        for t in list(self._threads):
            t.join(timeout)
