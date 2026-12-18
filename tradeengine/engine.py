"""Core execution + trade-management engine. Risk guards here OVERRIDE whatever the strategy alert asks for."""
import asyncio
import hashlib
import math
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .brokers import BracketOrder, Broker
from .instruments import INSTRUMENTS, normalize_symbol, round_tick
from .journal import Journal
from .models import Alert
from .news import NewsBlackouts
from .notifier import TradeAlertNotifier

UTC = timezone.utc
ET = ZoneInfo("America/New_York")


def _hm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(UTC)


@dataclass
class Position:
    trade_id: int
    strategy_id: str
    symbol: str
    direction: int            # +1 long, -1 short
    qty: int
    entry_price: float        # simulated fill (alert price + slippage)
    stop: float | None
    target: float | None
    entry_ts: str
    initial_risk_usd: float
    checked_until: str | None = None   # bars starting at/after this have not been fully evaluated
    pending_close: dict | None = None  # deferred close (min-hold rule)


class Engine:
    def __init__(self, cfg: dict, journal: Journal, broker: Broker, feed, clock=None,
                 news: NewsBlackouts | None = None, reports_dir=None, kill_file=None, notifier=None):
        self.cfg, self.j, self.broker, self.feed = cfg, journal, broker, feed
        self.clock = clock
        self.news = news or NewsBlackouts()
        self.reports_dir = Path(reports_dir) if reports_dir else None
        self.kill_file = Path(kill_file) if kill_file else None
        self.lock = asyncio.Lock()
        r, ss = cfg["risk"], cfg["session"]
        self.risk, self.sess = r, ss
        self.roll = _hm(ss["rollover"])
        self.slip_ticks = cfg["sim"]["slippage_ticks"]
        self.fee = cfg["sim"]["fee_per_side"]
        self._checking = False
        # Outbound paper-trade alerts (disabled unless TRADE_ALERT_WEBHOOK_URL/_SECRET are set). Never affects trading.
        self.notifier = notifier if notifier is not None else TradeAlertNotifier()
        self.secrets = {}
        self._load()

    # ------------------------------------------------------------------ state
    def now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(UTC)

    def trading_day(self, dt: datetime) -> str:
        et = dt.astimezone(ET)
        d = et.date()
        if et.time() >= self.roll:
            d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d.isoformat()

    def _fresh_state(self):
        sb = float(self.cfg["account"]["starting_balance"])
        dd = float(self.risk["trailing_drawdown"])
        return {"balance": sb, "hwm": sb, "threshold": sb - dd, "day": self.trading_day(self.now()),
                "day_realized": 0.0, "trades_today": 0, "consec_losses": 0, "day_lock": None,
                "killed": False, "kill_reason": None, "blown": False, "summary_day": None, "marks": {}}

    def _load(self):
        self.s = self.j.kv_get("state") or self._fresh_state()
        # Positions are tracked per (strategy_id, symbol) so independent strategies (e.g. C11_GAP_GO, V3C_OPEN_DRIVE
        # and A6_ONH_ONL_BR) can each hold their own MNQ position at the same time without colliding.
        self.positions: dict[tuple[str, str], Position] = {}
        for p in self.j.kv_get("positions") or []:
            self.positions[(p["strategy_id"], p["symbol"])] = Position(**p)
        self._save()

    def _equiv_limit(self, sym):
        r = self.risk
        base = float(r["max_total_mes_equiv"])
        if sym == "MNQ" and all(p.symbol == "MNQ" for p in self.positions.values()):
            return max(base, float(r.get("max_mnq_only_mes_equiv", base)))
        return base

    def _save(self):
        self.j.kv_set("state", self.s)
        self.j.kv_set("positions", [asdict(p) for p in self.positions.values()])

    def _event(self, type_, detail, severity="warn", signal_id=None):
        self.j.risk_event(iso(self.now()), self.s["day"], type_, detail, severity, signal_id)

    def _equity(self, event):
        self.j.equity(iso(self.now()), self.s["day"], round(self.s["balance"], 2), round(self.s["hwm"], 2),
                      round(self.s["threshold"], 2), event)

    def _update_threshold(self):
        t = self.s["hwm"] - float(self.risk["trailing_drawdown"])
        lock = float(self.risk.get("trail_lock_balance") or 0)
        if lock:
            t = min(t, lock)
        self.s["threshold"] = max(self.s["threshold"], t)

    def _rollover(self, now):
        day = self.trading_day(now)
        if day == self.s["day"]:
            return
        prev = self.s["day"]
        if self.risk["trailing_mode"] == "eod":
            self.s["hwm"] = max(self.s["hwm"], self.s["balance"])
            self._update_threshold()
        self._equity(f"eod:{prev}")
        if self.reports_dir and self.s.get("summary_day") != prev:
            self._write_summary(prev)
        self.s.update(day=day, day_realized=0.0, trades_today=0, consec_losses=0, day_lock=None)
        self._event("day_rollover", {"from": prev, "to": day, "balance": self.s["balance"],
                                     "hwm": self.s["hwm"], "threshold": self.s["threshold"]}, "info")
        self._save()

    def _write_summary(self, day):
        from .reporting import write_daily_summary
        try:
            write_daily_summary(self.j, day, self.reports_dir, self.status_dict())
            self.s["summary_day"] = day
        except Exception as e:
            self._event("summary_error", str(e))

    # ------------------------------------------------------------------ pricing
    def _spec(self, sym):
        return INSTRUMENTS[sym]

    def _slip(self, sym):
        return self.slip_ticks * self._spec(sym)["tick"]

    def _open_pnl(self, pos: Position) -> float:
        m = self.s["marks"].get(pos.symbol)
        if not m:
            return 0.0
        gross = (m[0] - pos.entry_price) * pos.direction * pos.qty * self._spec(pos.symbol)["point_value"]
        return gross - 2 * self.fee * pos.qty   # conservative: include round-trip fees

    def open_pnl(self) -> float:
        return sum(self._open_pnl(p) for p in self.positions.values())

    def _worst_case(self, pos: Position) -> float:
        if pos.stop is None:
            return float("inf")
        spec = self._spec(pos.symbol)
        dist = (pos.entry_price - pos.stop) * pos.direction + self._slip(pos.symbol)
        return max(0.0, dist) * spec["point_value"] * pos.qty + 2 * self.fee * pos.qty

    async def _market_ref(self, sym, alert_price=None):
        if alert_price:
            return alert_price, "alert"
        try:
            last = await self.feed.last(sym)
        except Exception:
            last = None
        if last:
            age = int((self.now() - last[1]).total_seconds())
            self.s["marks"][sym] = [last[0], iso(last[1]), self.feed.name]
            return last[0], f"feed:{self.feed.name}(age {age}s)"
        m = self.s["marks"].get(sym)
        if m:
            return m[0], f"last_mark:{m[2]}@{m[1]}"
        pos = next((p for p in self.positions.values() if p.symbol == sym), None)
        return (pos.entry_price if pos else None), "NO_PRICE(entry_fallback)"

    # ------------------------------------------------------------------ alerts
    async def handle_alert(self, alert: Alert, raw: dict) -> dict:
        async with self.lock:
            now = self.now()
            self._rollover(now)
            sym = normalize_symbol(alert.symbol)
            at = alert.alert_time()
            key = alert.alert_id or (hashlib.sha1(
                f"{alert.strategy_id}|{alert.symbol}|{alert.action}|{alert.timestamp}|{alert.entry}|{alert.qty}".encode()
            ).hexdigest() if alert.timestamp else None)
            sid = self.j.signal(received_at=iso(now), strategy_id=alert.strategy_id, symbol=sym or alert.symbol,
                                action=alert.action, qty=alert.qty, entry=alert.entry, stop=alert.stop,
                                target=alert.target, alert_ts=iso(at) if at else alert.timestamp, dedupe_key=key,
                                trading_day=self.s["day"], status="received", raw_json=raw)

            def reject(code, **detail):
                self.j.signal_status(sid, "rejected", code)
                self._event("signal_rejected", {"reason": code, "strategy_id": alert.strategy_id,
                                                "action": alert.action, "symbol": sym, **detail}, "info", sid)
                self._save()
                return {"status": "rejected", "reason": code, "signal_id": sid, **detail}

            if key and self.j.q("SELECT 1 FROM signals WHERE dedupe_key=? AND id<? AND status NOT IN ('rejected_duplicate') LIMIT 1", (key, sid)):
                self.j.signal_status(sid, "rejected_duplicate", "duplicate")
                return {"status": "rejected", "reason": "duplicate", "signal_id": sid}
            if at:
                age = (now - at).total_seconds()
                if age > self.risk["max_alert_age_sec"]:
                    return reject("stale_alert", age_sec=round(age))
                if age < -self.risk["max_future_skew_sec"]:
                    return reject("alert_timestamp_in_future", age_sec=round(age))

            if alert.action == "flatten":
                # symbol ALL / unknown -> flatten everything (global safety flatten); otherwise only THIS strategy's
                # positions on that symbol, so one strategy's flatten never closes another strategy's position.
                targets = (list(self.positions.values()) if sym is None else
                           [p for p in self.positions.values()
                            if p.symbol == sym and p.strategy_id == alert.strategy_id])
                out = [await self._request_close(p, "flatten_alert", alert.price, sid) for p in targets]
                self.j.signal_status(sid, "accepted", f"flatten {len(out)} position(s)")
                self._save()
                return {"status": "accepted", "action": "flatten", "results": out, "signal_id": sid}

            if sym is None:
                return reject("unknown_symbol", raw_symbol=alert.symbol)

            if alert.action == "exit":
                key = (alert.strategy_id, sym)
                if key in self.positions:
                    await self._monitor_locked()      # catch any earlier stop/target hit first
                pos = self.positions.get(key)         # only this strategy's own position
                if not pos:
                    others = [p for p in self.positions.values() if p.symbol == sym]
                    if others:
                        return reject("position_owned_by_other_strategy", owner=others[0].strategy_id)
                    self.j.signal_status(sid, "ignored", "no_open_position")
                    return {"status": "ignored", "reason": "no_open_position", "signal_id": sid}
                res = await self._request_close(pos, "exit_alert", alert.price or alert.entry, sid)
                self.j.signal_status(sid, "accepted", res["result"])
                self._save()
                return {"status": "accepted", "signal_id": sid, **res}

            return await self._entry(alert, sym, sid, now, reject)

    async def _entry(self, a: Alert, sym, sid, now, reject):
        r = self.risk
        direction = 1 if a.action == "entry_long" else -1
        if self.s["blown"]:
            return reject("account_blown_trailing_drawdown")
        if self.s["killed"]:
            return reject("kill_switch_active", kill_reason=self.s["kill_reason"])
        if self.s["day_lock"]:
            return reject("day_locked", lock=self.s["day_lock"])
        et = now.astimezone(ET)
        t = et.time()
        if et.weekday() >= 5 or not (_hm(self.sess["entry_start"]) <= t < _hm(self.sess["entry_end"])):
            return reject("outside_entry_window", now_et=et.strftime("%a %H:%M:%S"))
        news = self.news.active(et)
        if news:
            return reject("news_blackout", window=news)
        if self.s["trades_today"] >= r["max_trades_per_day"]:
            return reject("max_trades_per_day", trades_today=self.s["trades_today"])
        if self.s["consec_losses"] >= r["max_consecutive_losses"]:
            return reject("max_consecutive_losses", consec=self.s["consec_losses"])
        ref = a.ref_price()
        if not ref:
            return reject("missing_entry_price")
        if r["require_stop"] and not a.stop:
            return reject("missing_stop")
        if a.stop and (a.stop - ref) * direction >= 0:
            return reject("stop_on_wrong_side", entry=ref, stop=a.stop)
        if a.target and (a.target - ref) * direction <= 0:
            return reject("target_on_wrong_side", entry=ref, target=a.target)
        if a.qty < 1:
            return reject("qty_zero")

        # existing position of THIS strategy on this symbol (other strategies' positions are independent)
        pos = self.positions.get((a.strategy_id, sym))
        if pos:
            if pos.pending_close:
                return reject("position_closing")
            if pos.direction == direction:
                return reject("position_already_open_same_direction")
            if self.cfg["positions"]["on_opposite_entry"] != "reverse":
                return reject("opposite_position_open")
            res = await self._request_close(pos, "reverse", ref, sid)
            if res["result"] != "closed":
                return reject("reverse_blocked", detail=res)
            if self.s["day_lock"] or self.s["killed"]:
                return reject("locked_after_reverse_close", lock=self.s["day_lock"] or self.s["kill_reason"])
        if r.get("block_correlated_hedge", True):
            for p in self.positions.values():
                if p.symbol != sym and p.direction != direction:
                    return reject("correlated_hedge_blocked", other=f"{p.symbol} {'long' if p.direction > 0 else 'short'}")

        # sizing / caps
        spec = self._spec(sym)
        tick, pv = spec["tick"], spec["point_value"]
        slip = self._slip(sym)
        fill = round_tick(ref + slip * direction, tick)
        per_ct = (abs(fill - a.stop) + slip) * pv + 2 * self.fee if a.stop else float("inf")
        other = sum(self._worst_case(p) for p in self.positions.values())
        rem_day = float(r["internal_daily_stop"]) + self.s["day_realized"] - other - float(r.get("daily_loss_buffer", 0))
        rem_dd = self.s["balance"] - self.s["threshold"] - other
        budget = min(float(r["max_risk_per_trade"]), rem_day, rem_dd)
        caps = {
            "requested": a.qty,
            # per-symbol cap counts contracts already open on this symbol across ALL strategies
            "max_contracts": int(r["max_contracts"].get(sym, 0)) - sum(
                p.qty for p in self.positions.values() if p.symbol == sym),
            # MES-equivalent exposure cap: mixed MES+MNQ books keep max_total_mes_equiv (5.0); a book that is
            # MNQ-only (this entry is MNQ and no MES is open) may use max_mnq_only_mes_equiv (7.5 = 3 MNQ).
            "max_total_mes_equiv": math.floor((self._equiv_limit(sym) - sum(
                r["mes_equivalent"][p.symbol] * p.qty for p in self.positions.values()) + 1e-9) / r["mes_equivalent"][sym]),
            "max_total_micros": int(r["max_total_micros"]) - sum(p.qty for p in self.positions.values()),
            "risk_budget": math.floor(budget / per_ct) if per_ct > 0 and budget > 0 else 0,
        }
        qty = max(0, min(caps.values()))
        binding = min(caps, key=caps.get)
        if qty < 1:
            return reject("risk_size_zero", binding=binding, caps=caps, budget=round(budget, 2), per_contract_risk=round(per_ct, 2))
        if qty < a.qty:
            if not r["size_down_to_fit"]:
                return reject("qty_exceeds_limits", binding=binding, caps=caps)
            self._event("size_reduced", {"requested": a.qty, "allowed": qty, "binding": binding, "caps": caps,
                                         "budget": round(budget, 2), "per_contract_risk": round(per_ct, 2)}, "info", sid)

        side = "buy" if direction > 0 else "sell"
        order = BracketOrder(sym, side, qty, ref, a.stop, a.target, a.strategy_id, f"sig{sid}")
        oid = self.j.order(signal_id=sid, ts=iso(now), broker=self.broker.name, symbol=sym, side=side, qty=qty,
                           order_type="market+bracket", price=ref, stop=a.stop, target=a.target, status="submitted")
        try:
            res = await self.broker.place_bracket(order)
        except Exception as e:
            res = type("R", (), {"ok": False, "ref": None, "detail": {"error": str(e)}})()
        self.j._upd("orders", oid, {"status": "accepted" if res.ok else "error", "broker_ref": res.ref, "detail": str(res.detail)[:1000]})
        if not res.ok:
            self._event("broker_error", {"order_id": oid, "detail": res.detail}, "critical", sid)
            return reject("broker_error", detail=str(res.detail)[:300])

        risk_usd = abs(fill - a.stop) * pv * qty if a.stop else 0.0
        tid = self.j.trade_open(strategy_id=a.strategy_id, symbol=sym, direction="long" if direction > 0 else "short",
                                qty=qty, entry_ts=iso(now), entry_price=fill, stop=a.stop, target=a.target,
                                initial_risk_usd=round(risk_usd, 2), trading_day=self.s["day"], broker=self.broker.name,
                                signal_id=sid)
        self.j.fill(order_id=oid, trade_id=tid, ts=iso(now), symbol=sym, side=side, qty=qty, price=fill,
                    fee=round(self.fee * qty, 2), kind="entry", price_source=f"alert {ref} + {self.slip_ticks} tick slippage",
                    simulated=1)
        next_min = (now.replace(second=0, microsecond=0) + timedelta(minutes=1))
        self.positions[(a.strategy_id, sym)] = Position(tid, a.strategy_id, sym, direction, qty, fill, a.stop, a.target, iso(now),
                                       round(risk_usd, 2), checked_until=iso(next_min))
        self.s["trades_today"] += 1
        self.s["marks"][sym] = [ref, iso(now), "alert"]
        self.j.signal_status(sid, "accepted", f"filled {qty} @ {fill}")
        self._save()
        self._notify_entry(self.positions[(a.strategy_id, sym)], now)
        return {"status": "accepted", "signal_id": sid, "trade_id": tid, "qty": qty, "fill": fill,
                "stop": a.stop, "target": a.target, "broker": self.broker.name, "broker_ref": res.ref}

    # ------------------------------------------------------------------ closing
    async def _request_close(self, pos: Position, reason: str, price=None, signal_id=None) -> dict:
        now = self.now()
        held = (now - from_iso(pos.entry_ts)).total_seconds()
        min_hold = float(self.risk.get("min_hold_sec", 0))
        if held < min_hold:
            due = from_iso(pos.entry_ts) + timedelta(seconds=min_hold)
            pos.pending_close = {"reason": reason, "price": price, "due": iso(due), "signal_id": signal_id}
            self._event("min_hold_deferred", {"symbol": pos.symbol, "reason": reason, "held_sec": round(held, 1),
                                              "due": iso(due)}, "info", signal_id)
            self._save()
            return {"result": "deferred", "symbol": pos.symbol, "due": iso(due)}
        ref, src = await self._market_ref(pos.symbol, price)
        px = round_tick(ref - self._slip(pos.symbol) * pos.direction, self._spec(pos.symbol)["tick"])
        ok = await self._close(pos, px, reason, "market_exit", now, f"{src} - {self.slip_ticks} tick slippage", True, signal_id)
        return {"result": "closed" if ok else "close_failed", "symbol": pos.symbol, "exit": px}

    async def _close(self, pos: Position, px, reason, kind, ts: datetime, source, route, signal_id=None) -> bool:
        spec = self._spec(pos.symbol)
        oid = None
        if route:
            side = "sell" if pos.direction > 0 else "buy"
            oid = self.j.order(signal_id=signal_id, ts=iso(self.now()), broker=self.broker.name, symbol=pos.symbol,
                               side=side, qty=pos.qty, order_type="close_position", price=px, status="submitted")
            try:
                res = await self.broker.close_position(pos.symbol, pos.qty, pos.direction, px, reason)
            except Exception as e:
                res = type("R", (), {"ok": False, "ref": None, "detail": {"error": str(e)}})()
            self.j._upd("orders", oid, {"status": "accepted" if res.ok else "error", "broker_ref": res.ref,
                                        "detail": str(res.detail)[:1000]})
            if not res.ok:
                self._event("broker_close_error", {"symbol": pos.symbol, "reason": reason, "detail": res.detail},
                            "critical", signal_id)
                if self.broker.routes_externally:
                    return False
        gross = (px - pos.entry_price) * pos.direction * pos.qty * spec["point_value"]
        fees = 2 * self.fee * pos.qty
        net = gross - fees
        rmult = net / pos.initial_risk_usd if pos.initial_risk_usd > 0 else None
        self.j.fill(order_id=oid, trade_id=pos.trade_id, ts=iso(ts), symbol=pos.symbol,
                    side="sell" if pos.direction > 0 else "buy", qty=pos.qty, price=px, fee=round(self.fee * pos.qty, 2),
                    kind=kind, price_source=source, simulated=1)
        self.j.trade_close(pos.trade_id, exit_ts=iso(ts), exit_price=px, exit_reason=reason, gross_pnl=round(gross, 2),
                           fees=round(fees, 2), net_pnl=round(net, 2), r_multiple=round(rmult, 3) if rmult is not None else None)
        self.positions.pop((pos.strategy_id, pos.symbol), None)
        self.s["balance"] += net
        self.s["day_realized"] += net
        self.s["consec_losses"] = self.s["consec_losses"] + 1 if net < 0 else 0
        if self.risk["trailing_mode"] == "intraday":
            self.s["hwm"] = max(self.s["hwm"], self.s["balance"])
        self._update_threshold()
        self._equity(f"close trade {pos.trade_id} {reason} net {net:.2f}")
        if self.s["consec_losses"] >= self.risk["max_consecutive_losses"] and not self.s["day_lock"]:
            self.s["day_lock"] = "max_consecutive_losses"
            self._event("day_lock", {"reason": "max_consecutive_losses", "consec": self.s["consec_losses"]}, "critical")
        self._save()
        self._notify_exit(pos, px, reason, net, rmult, ts)
        await self._check_limits()
        return True

    async def _check_limits(self):
        if self._checking:
            return
        self._checking = True
        try:
            op = self.open_pnl()
            eq = self.s["balance"] + op
            if self.risk["trailing_mode"] == "intraday":
                self.s["hwm"] = max(self.s["hwm"], eq)
                self._update_threshold()
            if not self.s["blown"] and eq <= self.s["threshold"]:
                self.s.update(blown=True, killed=True, kill_reason="trailing_drawdown_breach")
                self._event("trailing_drawdown_breach", {"equity": round(eq, 2), "threshold": self.s["threshold"],
                                                         "open_pnl": round(op, 2)}, "critical")
                await self._flatten_locked("trailing_drawdown_breach")
            day_pnl = self.s["day_realized"] + op
            if day_pnl <= -float(self.risk["daily_loss_limit"]) and self.s["day_lock"] != "daily_loss_limit":
                self.s["day_lock"] = "daily_loss_limit"
                self._event("daily_loss_limit_breach", {"day_pnl": round(day_pnl, 2)}, "critical")
                await self._flatten_locked("daily_loss_limit")
            elif day_pnl <= -float(self.risk["internal_daily_stop"]) and not self.s["day_lock"]:
                self.s["day_lock"] = "internal_daily_stop"
                self._event("day_lock", {"reason": "internal_daily_stop", "day_pnl": round(day_pnl, 2),
                                         "limit": self.risk["internal_daily_stop"]}, "critical")
                await self._flatten_locked("internal_daily_stop")
            self._save()
        finally:
            self._checking = False

    async def _flatten_locked(self, reason):
        out = []
        for p in list(self.positions.values()):
            if p.pending_close:
                continue
            out.append(await self._request_close(p, reason))
        return out

    # ------------------------------------------------------------------ monitoring
    def _bar_hit(self, pos: Position, b):
        tick = self._spec(pos.symbol)["tick"]
        slip = self._slip(pos.symbol)
        if pos.direction > 0:
            if pos.stop and b.low <= pos.stop:
                return round_tick(min(pos.stop, b.open) - slip, tick), "stop"
            if pos.target and b.high >= pos.target + tick:
                return pos.target, "target"
        else:
            if pos.stop and b.high >= pos.stop:
                return round_tick(max(pos.stop, b.open) + slip, tick), "stop"
            if pos.target and b.low <= pos.target - tick:
                return pos.target, "target"
        return None

    async def _monitor_locked(self):
        for pos in list(self.positions.values()):
            try:
                sym = pos.symbol
                bars = await self.feed.bars(sym)
                last = await self.feed.last(sym)
            except Exception as e:
                self._event("feed_error", str(e))
                continue
            if last:
                self.s["marks"][sym] = [last[0], iso(last[1]), self.feed.name]
            start = from_iso(pos.checked_until) if pos.checked_until else from_iso(pos.entry_ts)
            todo = [b for b in bars if b.ts >= start]
            for i, b in enumerate(todo):
                hit = self._bar_hit(pos, b)
                if hit:
                    px, kind = hit
                    src = f"{self.feed.name} 1m bar {iso(b.ts)} O{b.open} H{b.high} L{b.low} C{b.close}"
                    await self._close(pos, px, f"{kind}_hit", kind, b.ts, src, route=False)
                    break
                if i < len(todo) - 1:   # last bar may still be forming; re-check it next poll
                    pos.checked_until = iso(b.ts + timedelta(minutes=1))
        self._save()
        await self._check_limits()

    async def scheduler_step(self):
        async with self.lock:
            now = self.now()
            self._rollover(now)
            if self.kill_file and self.kill_file.exists() and not self.s["killed"]:
                await self._kill_locked("kill_file_present")
            if self.positions:
                await self._monitor_locked()
            for p in list(self.positions.values()):
                pc = p.pending_close
                if pc and now >= from_iso(pc["due"]):
                    p.pending_close = None
                    await self._request_close(p, pc["reason"] + "(deferred)", pc.get("price"), pc.get("signal_id"))
            et = now.astimezone(ET)
            if self.positions and et.weekday() < 5 and _hm(self.sess["flatten_time"]) <= et.time() < self.roll:
                for p in list(self.positions.values()):
                    if not p.pending_close:
                        self._event("flatten_time", {"symbol": p.symbol, "time_et": et.strftime("%H:%M:%S")}, "info")
                        await self._request_close(p, "flatten_time")
            if self.positions and self.cfg["news"].get("flatten_at_window_start"):
                w = self.news.active(et)
                if w:
                    for p in list(self.positions.values()):
                        if not p.pending_close:
                            await self._request_close(p, f"news_blackout:{w}")
            if (self.reports_dir and et.weekday() < 5 and _hm(self.sess["summary_time"]) <= et.time() < self.roll
                    and self.s.get("summary_day") != self.s["day"]):
                self._write_summary(self.s["day"])
            self._save()

    # ------------------------------------------------------------------ outbound alerts
    def _et_str(self, dt: datetime) -> str:
        return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S %Z")

    def _notify_entry(self, pos: Position, now: datetime):
        try:
            if not self.notifier.enabled:
                return
            self.notifier.notify({
                "event_type": "entry", "trade_id": pos.trade_id, "strategy_id": pos.strategy_id,
                "symbol": pos.symbol, "side": "LONG" if pos.direction > 0 else "SHORT", "qty": pos.qty,
                "entry_price": pos.entry_price, "stop_price": pos.stop, "target_price": pos.target,
                "risk_usd": pos.initial_risk_usd, "time_et": self._et_str(now),
                "paper_balance": round(self.s["balance"], 2), "paper_only": True,
            })
        except Exception as e:
            self._event("trade_alert_error", {"stage": "entry", "error": type(e).__name__}, "warn")

    def _notify_exit(self, pos: Position, px, reason: str, net: float, rmult, ts: datetime):
        # Called only from _close() after the position was really closed, so 0-position flattens never alert.
        try:
            if not self.notifier.enabled:
                return
            base = reason.split("(")[0]
            is_flatten = not (base.startswith("exit") or base in ("stop_hit", "target_hit", "reverse"))
            self.notifier.notify({
                "event_type": "flatten" if is_flatten else "exit",
                "trade_id": pos.trade_id, "strategy_id": pos.strategy_id, "symbol": pos.symbol,
                "side": "LONG" if pos.direction > 0 else "SHORT", "qty": pos.qty,
                "entry_price": pos.entry_price, "exit_price": px, "exit_reason": reason,
                "net_pnl": round(net, 2), "r_multiple": round(rmult, 3) if rmult is not None else None,
                "day_realized": round(self.s["day_realized"], 2), "paper_balance": round(self.s["balance"], 2),
                "time_et": self._et_str(self.now()), "paper_only": True,
            })
        except Exception as e:
            self._event("trade_alert_error", {"stage": "exit", "error": type(e).__name__}, "warn")

    # ------------------------------------------------------------------ controls
    async def _kill_locked(self, reason):
        self.s.update(killed=True, kill_reason=reason)
        self._event("kill_switch", {"reason": reason}, "critical")
        out = await self._flatten_locked(f"kill_switch:{reason}")
        self._save()
        return out

    async def kill(self, reason="manual"):
        async with self.lock:
            return await self._kill_locked(reason)

    async def unkill(self, force_reset_blown=False):
        async with self.lock:
            if self.s["blown"] and not force_reset_blown:
                return {"ok": False, "reason": "account blown (trailing DD); reset requires force_reset_blown"}
            if self.kill_file and self.kill_file.exists():
                return {"ok": False, "reason": f"remove kill file {self.kill_file} first"}
            if self.s["blown"]:
                self.s["blown"] = False
                self._event("blown_reset", "manual reset", "critical")
            self.s.update(killed=False, kill_reason=None)
            self._event("kill_switch_cleared", "manual", "warn")
            self._save()
            return {"ok": True}

    async def flatten_all(self, reason="manual_flatten"):
        async with self.lock:
            return await self._flatten_locked(reason)

    def status_dict(self) -> dict:
        op = self.open_pnl()
        return {
            "now_et": self.now().astimezone(ET).strftime("%Y-%m-%d %H:%M:%S %Z"),
            "broker": self.broker.describe(), "feed": getattr(self.feed, "name", "?"),
            "feed_error": getattr(self.feed, "last_error", None),
            "account": {**{k: self.s[k] for k in ("balance", "hwm", "threshold", "day", "day_realized", "trades_today",
                                                   "consec_losses", "day_lock", "killed", "kill_reason", "blown")},
                        "open_pnl": round(op, 2), "equity": round(self.s["balance"] + op, 2),
                        "dd_buffer": round(self.s["balance"] + op - self.s["threshold"], 2)},
            "positions": [asdict(p) for p in self.positions.values()],
            "marks": self.s["marks"],
            "risk_config": self.risk, "session": self.sess,
            "upcoming_news_blackouts": self.news.upcoming(self.now().astimezone(ET)),
        }
