"""Metrics + daily summary from the SQLite journal. Numbers come only from journaled (simulated) trades."""
import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
FENCE = chr(96) * 3


def closed_trades(j, since=None, until=None, strategy=None):
    sql, args = "SELECT * FROM trades WHERE status='closed'", []
    if since:
        sql += " AND trading_day>=?"; args.append(since)
    if until:
        sql += " AND trading_day<=?"; args.append(until)
    if strategy:
        sql += " AND strategy_id=?"; args.append(strategy)
    return j.q(sql + " ORDER BY exit_ts", tuple(args))


def tod_bucket(ts: str, minutes=30) -> str:
    et = datetime.fromisoformat(ts).astimezone(ET)
    m = (et.hour * 60 + et.minute) // minutes * minutes
    return f"{m // 60:02d}:{m % 60:02d}"


def metrics(trades, starting_balance=None) -> dict:
    n = len(trades)
    if not n:
        return {"trades": 0}
    pnl = [t["net_pnl"] for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    gp, gl = sum(wins), -sum(losses)
    rs = [t["r_multiple"] for t in trades if t["r_multiple"] is not None]
    eq = peak = mdd = 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    daily = defaultdict(float)
    for t in trades:
        daily[t["trading_day"]] += t["net_pnl"]
    d = list(daily.values())
    sharpe = sortino = None
    if len(d) >= 2:
        mu = sum(d) / len(d)
        sd = math.sqrt(sum((x - mu) ** 2 for x in d) / (len(d) - 1))
        dn = math.sqrt(sum(min(0, x) ** 2 for x in d) / len(d))
        sharpe = round(mu / sd * math.sqrt(252), 2) if sd > 0 else None
        sortino = round(mu / dn * math.sqrt(252), 2) if dn > 0 else None
    return {
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / n, 3),
        "net_pnl": round(sum(pnl), 2), "gross_profit": round(gp, 2), "gross_loss": round(gl, 2),
        "profit_factor": round(gp / gl, 2) if gl > 0 else None,
        "expectancy": round(sum(pnl) / n, 2),
        "avg_win": round(gp / len(wins), 2) if wins else None,
        "avg_loss": round(-gl / len(losses), 2) if losses else None,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "max_drawdown": round(mdd, 2), "days": len(d),
        "sharpe_daily_ann": sharpe, "sortino_daily_ann": sortino,
        "fees": round(sum(t["fees"] or 0 for t in trades), 2),
    }


def grouped(trades, keyfn):
    g = defaultdict(list)
    for t in trades:
        g[keyfn(t)].append(t)
    return {k: metrics(v) for k, v in sorted(g.items())}


COLS = ["trades", "win_rate", "net_pnl", "profit_factor", "expectancy", "avg_r", "max_drawdown"]


def md_table(rows: dict, first="group") -> str:
    out = ["| " + " | ".join([first] + COLS) + " |", "|" + "---|" * (len(COLS) + 1)]
    for k, m in rows.items():
        out.append("| " + " | ".join([str(k)] + [str(m.get(c, "")) for c in COLS]) + " |")
    return "\n".join(out)


def full_report(j, since=None, until=None) -> dict:
    tr = closed_trades(j, since, until)
    return {
        "overall": metrics(tr),
        "by_strategy": grouped(tr, lambda t: t["strategy_id"]),
        "by_strategy_symbol": grouped(tr, lambda t: f'{t["strategy_id"]}/{t["symbol"]}'),
        "by_time_of_day_et": grouped(tr, lambda t: tod_bucket(t["entry_ts"])),
        "by_exit_reason": grouped(tr, lambda t: t["exit_reason"]),
    }


def report_md(rep: dict, title="Performance") -> str:
    o = rep["overall"]
    lines = [f"# {title}", "", "SIMULATED fills (paper). Not broker fills.", "", "## Overall", "",
             FENCE, json.dumps(o, indent=1), FENCE]
    for k, label in [("by_strategy", "By strategy"), ("by_strategy_symbol", "By strategy/symbol"),
                     ("by_time_of_day_et", "By entry time (ET, 30-min)"), ("by_exit_reason", "By exit reason")]:
        if rep.get(k):
            lines += ["", f"## {label}", "", md_table(rep[k])]
    return "\n".join(lines) + "\n"


def daily_summary_md(j, day, state=None) -> str:
    tr = j.q("SELECT * FROM trades WHERE trading_day=? ORDER BY entry_ts", (day,))
    closed = [t for t in tr if t["status"] == "closed"]
    sig = j.q("SELECT status, COUNT(*) n FROM signals WHERE trading_day=? GROUP BY status", (day,))
    rej = j.q("SELECT reason, COUNT(*) n FROM signals WHERE trading_day=? AND status LIKE 'rejected%' GROUP BY reason ORDER BY n DESC", (day,))
    ev = j.q("SELECT ts, type, severity, detail FROM risk_events WHERE trading_day=? AND severity IN ('warn','critical') ORDER BY id", (day,))
    m = metrics(closed)
    L = [f"# Daily summary - trading day {day}", "", "Paper / simulated fills.", "",
         f"- Closed trades: {m.get('trades', 0)}  |  Net P&L: {m.get('net_pnl', 0)}  |  Win rate: {m.get('win_rate', '-')}"
         f"  |  PF: {m.get('profit_factor', '-')}  |  Avg R: {m.get('avg_r', '-')}  |  Fees: {m.get('fees', 0)}",
         "- Signals: " + ", ".join(f"{s['status']}={s['n']}" for s in sig)]
    if state:
        a = state["account"]
        L.append(f"- Account: balance {a['balance']:.2f}, HWM {a['hwm']:.2f}, trailing threshold {a['threshold']:.2f}, "
                 f"day lock {a['day_lock']}, kill {a['killed']} ({a['kill_reason']}), blown {a['blown']}")
    if closed:
        L += ["", "| # | strategy | sym | dir | qty | entry ET | entry | exit | reason | net | R |", "|---|---|---|---|---|---|---|---|---|---|---|"]
        for t in closed:
            et = datetime.fromisoformat(t["entry_ts"]).astimezone(ET).strftime("%H:%M:%S")
            L.append(f"| {t['id']} | {t['strategy_id']} | {t['symbol']} | {t['direction']} | {t['qty']} | {et} | {t['entry_price']} | "
                     f"{t['exit_price']} | {t['exit_reason']} | {t['net_pnl']} | {t['r_multiple']} |")
    if rej:
        L += ["", "Rejections: " + ", ".join(f"{r['reason']} x{r['n']}" for r in rej)]
    if ev:
        L += ["", "Risk events:"] + [f"- {e['ts']} [{e['severity']}] {e['type']}: {e['detail'][:200]}" for e in ev]
    return "\n".join(L) + "\n"


def write_daily_summary(j, day, out_dir, state=None) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"{day}.md"
    p.write_text(daily_summary_md(j, day, state))
    return p
