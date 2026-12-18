# MES/MNQ paper execution + trade-management engine

TradingView alert (JSON webhook) -> this engine (FastAPI, Python 3.13) -> broker adapter -> Tradovate eval/demo account
(via CrossTrade, which links Tradovate through Tradovate's own OAuth "Link Demo") -> later Tradesyncer copies that lead account.

**Paper only.** Default broker is `SimBroker`: nothing leaves this box. A bridge adapter is only used when every bridge
variable is set **and** `ENGINE_PAPER_ACK=I_CONFIRM_EVAL_OR_DEMO_ACCOUNT` **and** the account is listed in
`PAPER_ACCOUNT_ALLOWLIST`. Otherwise the engine logs why and stays on SimBroker.

## Layout
| path | what |
|---|---|
| tradeengine/server.py | FastAPI app: POST /webhook, GET /health, GET /status, POST /admin/{kill,unkill,flatten} (admin = X-Admin-Token header) |
| tradeengine/engine.py | order flow, position state, risk guards, stop/target monitoring, flatten-time scheduler, kill switch |
| tradeengine/models.py | alert schema (docs/ALERTS.md) |
| tradeengine/brokers/ | sim.py (default), crosstrade.py (PRIMARY bridge, implemented), pickmytrade.py (secondary, implemented), traderspost.py (stub), tradovate_api.py (direct-API stub, demo URL only) |
| tradeengine/feed.py | Yahoo 1-minute bars for SimBroker stop/target checks (free, ~10 min delayed) |
| tradeengine/journal.py | SQLite: signals, orders, fills, trades, risk_events, equity, kv(state) |
| tradeengine/reporting.py, scripts/metrics.py, scripts/daily_summary.py | metrics + daily summary |
| config/engine.toml | all risk/session/sim settings (placeholders until a prop firm is chosen) |
| config/news_blackouts.toml | dated ET blackout windows (CPI, NFP, FOMC through mid/late 2027) |
| bin/start.sh, bin/stop.sh, bin/tunnel.sh, bin/kill_switch.sh | process control |
| tests/test_engine.py | 22 end-to-end tests (HTTP -> engine -> SimBroker / mocked bridges) |
| data/journal.sqlite | live journal; reports/daily/DAY.md daily summaries; logs/ |

## Run
```bash
cd /workspace/trading/engine
bin/start.sh                     # background engine on 127.0.0.1:8787 (restart loop, logs/engine.log)
bin/tunnel.sh                    # Cloudflare quick tunnel -> run/public_url.txt (see Exposure)
/workspace/trading/.venv/bin/python scripts/ctl.py status          # kill | unkill | flatten
/workspace/trading/.venv/bin/python scripts/send_test_alert.py --entry 7050 --stop 7045 --target 7060
/workspace/trading/.venv/bin/python scripts/metrics.py             # --since 2027-01-01 --json
/workspace/trading/.venv/bin/python scripts/daily_summary.py --day 2027-01-06
/workspace/trading/.venv/bin/python -m pytest -q                  # tests
bin/kill_switch.sh               # emergency: creates run/KILL -> flatten + block entries within ~1 s
bin/stop.sh                      # stop engine + tunnel
```

## Risk guards (server-side; override the strategy)
Placeholders for a 50K eval pending prop firm selection, edit config/engine.toml:
- daily loss: firm limit $1,000; **internal stop $600** incl. open P&L -> flatten + lock until the 6 PM ET rollover. New entries are sized so worst-case loss to stop (plus 1-tick slip and fees) fits inside the remaining $600.
- trailing drawdown $2,000, **EOD mode**: high-water mark updates from the end-of-day balance at the 6 PM ET rollover, but a breach is checked **intraday including open P&L**. A breach = account "blown": kill + flatten; needs a manual forced reset. `trailing_mode="intraday"` makes the HWM follow open equity. `trail_lock_balance` stops the trail (placeholder 50,000).
- size: max 5 MES / 3 MNQ, 5.0 MES-equivalent total for mixed MES+MNQ books and 7.5 for MNQ-only books (MNQ = 2.5; lets V3C_OPEN_DRIVE, C11_GAP_GO and A6_ONH_ONL_BR each hold 1 MNQ), firm cap 30 micros, max $250 risk per trade; size-down-to-fit.
- max 6 trades/day, max 3 consecutive losses (locks the day), stop required and on the correct side.
- **min hold 10 s**: any close requested < 10 s after entry is deferred until 10 s.
- **no correlated hedge**: rejects an MES position opposite to an open MNQ position (and vice versa).
- one position per (strategy_id, symbol), owned by the strategy that opened it, so several strategies (e.g. V3C_OPEN_DRIVE + C11_GAP_GO + A6_ONH_ONL_BR) can hold MNQ at the same time; a strategy's exit/flatten only closes its own position (flatten with symbol ALL closes everything); same-strategy opposite signal = close then reverse. Per-symbol contract caps, exposure caps, the $600 internal daily stop and the $2,000 EOD trailing drawdown apply across all strategies combined.
- entries only 09:30-15:45 ET on weekdays; **flatten all at 15:55 ET** (firm deadline 16:00); news blackouts; stale (>90 s) and duplicate alerts rejected.
- kill switch: POST /admin/kill, `scripts/ctl.py kill`, or the run/KILL file.

## SimBroker assumptions
Market entry/exit and stop fills: 1 tick adverse slippage per side; a stop gapped through fills at the bar open +/- 1 tick.
Target (limit) fills at the limit price only when price trades 1 tick through it. Fees $0.62 per contract per side (assumption).
If stop and target are both touched in one bar, the stop is assumed first. Stop/target checks use Yahoo 1-minute bars
(about 10 minutes delayed; measured 601 s on 2026-12-16), so TradingView exit alerts carrying `price` are the timely path.
Every fill row records its price source.

## Going to a Tradovate eval/demo via CrossTrade (primary)
Tuan provides: a CrossTrade account (Standard plan) with the Tradovate prop/demo account linked through "Link Demo" (Tradovate OAuth),
then the CrossTrade webhook URL (My Account), the CrossTrade secret key, and the exact account name. Put them in .env:
```
BROKER=crosstrade
XT_WEBHOOK_URL=https://app.crosstrade.io/v1/send/<uid>/<channel>
XT_SECRET_KEY=...
XT_ACCOUNT=<eval/demo account name>
PAPER_ACCOUNT_ALLOWLIST=<same name>
ENGINE_PAPER_ACK=I_CONFIRM_EVAL_OR_DEMO_ACCOUNT
BRIDGE_DRY_RUN=1        # first: log the exact payloads without sending; remove once checked
```
Payloads sent (CrossTrade flat JSON): `{"key","command":"place","account","instrument":"MES1!","action":"buy","qty":2,"order_type":"market","tif":"day","destination":"tradovate","take_profit":"7058.75","stop_loss":"7040.25"}`
(bare numbers are absolute prices, giving a Tradovate-native OSO bracket held at the broker) and
`{"key","command":"closeposition","account","instrument","destination":"tradovate"}` for exits, flattens, and kill.
PickMyTrade (secondary): BROKER=pickmytrade with PMT_WEBHOOK_URL, PMT_TOKEN, PMT_ACCOUNT_ID.

In bridge mode the engine keeps a **shadow** SimBroker ledger (same fill model) for its risk guards. It cannot read real
broker fills yet, so the prop firm's own limits remain the final authority. Reconciliation against Tradovate fills is a TODO.

## Exposure
`bin/tunnel.sh` starts a trycloudflare quick tunnel. **On this box it cannot connect**: Cloudflare's edge needs outbound port
7844 (QUIC or HTTP/2), and this box's egress closes it (TLS handshake EOF). Options:
1. Run `cloudflared tunnel --url http://<engine-host>:8787` on a machine with normal egress (e.g. Tuan's Mac, though its
   corporate VPN may also block 7844), or host the engine on a small VPS/Render instance.
2. Named tunnel (stable hostname, needs a domain on Cloudflare): `cloudflared tunnel login` (or create one through the API with
   CLOUDFLARE_API_TOKEN: POST /accounts/{id}/cfd_tunnel), `cloudflared tunnel create mes-engine`, add a DNS CNAME
   `hooks.<domain>` to `<tunnel-id>.cfargotunnel.com`, then `cloudflared tunnel run --url http://127.0.0.1:8787 mes-engine`.
   It needs port 7844 too.
