"""C11_GAP_GO (09:35 ET), V3C_OPEN_DRIVE (09:45 ET) and A6_ONH_ONL_BR (09:35-11:30 ET) running on MNQ,
SimBroker paper only."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_engine import Rig, bar, et  # noqa: E402
from tradeengine.engine import Engine  # noqa: E402
from tradeengine.brokers import SimBroker  # noqa: E402

C11, V3C, A6 = "C11_GAP_GO", "V3C_OPEN_DRIVE", "A6_ONH_ONL_BR"


def c11_entry(rig, side="entry_long", stop=20900.0):
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    return rig.alert(side, "MNQ1!", qty=1, entry=21000, stop=stop if side == "entry_long" else 42100 - stop,
                     strategy=C11)


def v3c_entry(rig, side="entry_long"):
    rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    stop = 20950.0 if side == "entry_long" else 21050.0
    return rig.alert(side, "MNQ1!", qty=1, entry=21000, stop=stop, strategy=V3C)


def open_strats(rig):
    return sorted((p.strategy_id, p.direction) for p in rig.eng.positions.values())


def test_same_direction_both_open_and_independent_exits(tmp_path):
    rig = Rig(tmp_path)
    _, a = c11_entry(rig)
    _, b = v3c_entry(rig)
    assert a["status"] == "accepted" and b["status"] == "accepted", (a, b)
    assert open_strats(rig) == [(C11, 1), (V3C, 1)]
    # C11 stop/exit closes only C11
    rig.clock.add(minutes=5)
    _, x = rig.alert("exit", "MNQ1!", price=20990, strategy=C11)
    assert x["result"] == "closed"
    assert open_strats(rig) == [(V3C, 1)]
    # V3c flatten closes only V3c
    rig.clock.add(minutes=5)
    _, f = rig.alert("flatten", "MNQ1!", price=21010, strategy=V3C)
    assert f["status"] == "accepted" and not rig.eng.positions
    rows = rig.j.q("SELECT strategy_id, status FROM trades ORDER BY id")
    assert [(r["strategy_id"], r["status"]) for r in rows] == [(C11, "closed"), (V3C, "closed")]


def test_other_strategy_flatten_or_exit_while_flat_does_not_touch_owner(tmp_path):
    rig = Rig(tmp_path)
    _, b = v3c_entry(rig)
    assert b["status"] == "accepted"
    rig.clock.add(minutes=1)
    # C11 is flat and sends flatten/exit for MNQ -> must NOT close V3c
    _, f = rig.alert("flatten", "MNQ1!", price=21000, strategy=C11)
    assert f["status"] == "accepted" and f["results"] == []
    _, x = rig.alert("exit", "MNQ1!", price=21000, strategy=C11)
    assert x["reason"] == "position_owned_by_other_strategy"
    assert open_strats(rig) == [(V3C, 1)]
    # global flatten (symbol ALL) still closes everything
    rig.clock.add(minutes=1)
    _, g = rig.alert("flatten", "ALL", price=21000, strategy=C11)
    assert g["status"] == "accepted" and not rig.eng.positions


def test_opposite_direction_tracked_separately(tmp_path):
    rig = Rig(tmp_path)
    _, a = c11_entry(rig, "entry_long")
    _, b = v3c_entry(rig, "entry_short")
    assert a["status"] == "accepted" and b["status"] == "accepted", (a, b)
    assert open_strats(rig) == [(C11, 1), (V3C, -1)]
    rig.clock.add(minutes=5)
    _, x = rig.alert("flatten", "MNQ1!", price=21000, strategy=V3C)
    assert open_strats(rig) == [(C11, 1)]


def test_same_strategy_rules_unchanged(tmp_path):
    rig = Rig(tmp_path)
    c11_entry(rig)
    rig.clock.add(minutes=1)
    _, d = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20900, strategy=C11)
    assert d["reason"] == "position_already_open_same_direction"


def test_feed_stop_hit_closes_only_that_strategys_position(tmp_path):
    rig = Rig(tmp_path)
    c11_entry(rig, stop=20900.0)
    v3c_entry(rig)  # V3c stop 20950
    rig.feed.set_bars("MNQ", [bar(et(2027, 1, 6, 9, 50), 21000, 21001, 20940, 20945)])
    rig.clock.set_et(2027, 1, 6, 9, 52)
    rig.step()
    assert open_strats(rig) == [(C11, 1)]
    t = rig.j.q("SELECT strategy_id, exit_reason FROM trades WHERE status='closed'")
    assert [(r["strategy_id"], r["exit_reason"]) for r in t] == [(V3C, "stop_hit")]


def test_symbol_contract_cap_shared_across_strategies(tmp_path):
    rig = Rig(tmp_path)
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    _, a = rig.alert("entry_long", "MNQ1!", qty=3, entry=21000, stop=20990, strategy=C11)
    assert a["status"] == "accepted" and a["qty"] == 3
    rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    _, b = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20990, strategy=V3C)
    assert b["status"] == "rejected" and b["reason"] == "risk_size_zero" and b["binding"] == "max_contracts"


def test_shared_daily_stop_combined_open_loss(tmp_path):
    rig = Rig(tmp_path)
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    _, a = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20900, strategy=C11)
    rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    _, b = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20900, strategy=V3C)
    assert a["status"] == "accepted" and b["status"] == "accepted", (a, b)
    rig.clock.set_et(2027, 1, 6, 9, 50)
    # each position alone is ~ -$320 open (160 pts * $2); combined ~ -$640 -> shared $600 daily stop
    rig.feed.set_last("MNQ", 20840.0, rig.clock())
    rig.step()
    assert rig.eng.s["day_lock"] == "internal_daily_stop"
    assert not rig.eng.positions
    assert {r["exit_reason"] for r in rig.j.q("SELECT exit_reason FROM trades")} == {"internal_daily_stop"}


def test_shared_trailing_dd_combined(tmp_path):
    rig = Rig(tmp_path)
    rig.eng.s.update(balance=48600.0, threshold=48000.0)   # $600 buffer
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    _, a = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20900, strategy=C11)
    rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    _, b = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20900, strategy=V3C)
    assert a["status"] == "accepted" and b["status"] == "accepted", (a, b)
    rig.clock.set_et(2027, 1, 6, 9, 50)
    rig.feed.set_last("MNQ", 20845.0, rig.clock())   # ~-$310 open each -> combined ~-$625 > $600 buffer
    rig.step()
    assert rig.eng.s["blown"] and rig.eng.s["kill_reason"] == "trailing_drawdown_breach"
    assert not rig.eng.positions


def test_restart_restores_both_positions(tmp_path):
    rig = Rig(tmp_path)
    c11_entry(rig)
    v3c_entry(rig)
    eng2 = Engine(rig.cfg, rig.j, SimBroker(), rig.feed, clock=rig.clock)
    assert sorted(eng2.positions) == [(C11, "MNQ"), (V3C, "MNQ")]


def test_pine_payloads_validate(tmp_path):
    """Payloads shaped exactly like c11_gap_and_go.pine / v3c_opening_drive.pine f_entry_msg / f_exit_msg."""
    from test_engine import SECRET
    rig = Rig(tmp_path)
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    for sid in (C11, V3C):
        ts = rig.clock().strftime("%Y-%m-%dT%H:%M:%S+0000")   # Pine str.format_time(..., "...ssZ", "UTC")
        raw = ('{"secret":"%s","strategy_id":"%s","symbol":"MNQ1!","action":"entry_long","qty":1,'
               '"entry":21000.00,"stop":20900.00,"target":null,"price":21000.00,"timestamp":"%s"}' % (SECRET, sid, ts))
        r = rig.client.post("/webhook", content=raw, headers={"content-type": "application/json"})
        assert r.json()["status"] == "accepted", r.json()
        rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    rig.clock.add(minutes=3)
    ts = rig.clock().strftime("%Y-%m-%dT%H:%M:%S+0000")
    for sid, act in ((C11, "exit"), (V3C, "flatten")):
        raw = ('{"secret":"%s","strategy_id":"%s","symbol":"MNQ1!","action":"%s","price":21010.00,'
               '"timestamp":"%s"}' % (SECRET, sid, act, ts))
        r = rig.client.post("/webhook", content=raw, headers={"content-type": "application/json"})
        assert r.json()["status"] == "accepted", r.json()
    assert not rig.eng.positions
    rig.client.__exit__(None, None, None)


# ---------------------------------------------------------------- three strategies (cap 3 MNQ)
def a6_entry(rig, side="entry_long"):
    rig.clock.set_et(2027, 1, 6, 9, 50, 2)
    stop = 20940.0 if side == "entry_long" else 21060.0
    return rig.alert(side, "MNQ1!", qty=1, entry=21000, stop=stop, strategy=A6)


def test_three_strategies_hold_three_mnq_independent_exits_and_fourth_capped(tmp_path):
    rig = Rig(tmp_path)
    _, a = c11_entry(rig)
    _, b = v3c_entry(rig)
    _, c = a6_entry(rig)
    assert a["status"] == b["status"] == c["status"] == "accepted", (a, b, c)
    assert (a["qty"], b["qty"], c["qty"]) == (1, 1, 1)
    assert open_strats(rig) == [(A6, 1), (C11, 1), (V3C, 1)]
    assert sum(p.qty for p in rig.eng.positions.values()) == 3
    # a 4th MNQ contract (another strategy) is capped
    rig.clock.add(minutes=1)
    _, d = rig.alert("entry_long", "MNQ1!", qty=1, entry=21000, stop=20990, strategy="S4_EXTRA")
    assert d["status"] == "rejected" and d["reason"] == "risk_size_zero", d
    assert d["binding"] in ("max_contracts", "max_total_mes_equiv"), d
    assert sum(p.qty for p in rig.eng.positions.values()) == 3
    # each strategy's exit/flatten closes only its own position
    rig.clock.add(minutes=5)
    _, x = rig.alert("exit", "MNQ1!", price=20990, strategy=A6)
    assert x["result"] == "closed"
    assert open_strats(rig) == [(C11, 1), (V3C, 1)]
    rig.clock.add(minutes=1)
    _, f = rig.alert("flatten", "MNQ1!", price=21000, strategy=A6)   # A6 already flat -> touches nobody
    assert f["status"] == "accepted" and open_strats(rig) == [(C11, 1), (V3C, 1)]
    rig.clock.add(minutes=1)
    _, x = rig.alert("flatten", "MNQ1!", price=21010, strategy=C11)
    assert x["status"] == "accepted" and open_strats(rig) == [(V3C, 1)]
    rig.clock.add(minutes=1)
    _, x = rig.alert("exit", "MNQ1!", price=21010, strategy=V3C)
    assert x["result"] == "closed" and not rig.eng.positions
    rows = rig.j.q("SELECT strategy_id, status FROM trades ORDER BY id")
    assert [(r["strategy_id"], r["status"]) for r in rows] == [(C11, "closed"), (V3C, "closed"), (A6, "closed")]


def test_three_strategies_pine_payloads_accepted(tmp_path):
    """Pine-shaped JSON payloads for all three strategies are accepted up to 3 combined MNQ.
    Stops are 40 pts (~$85 worst case each) so the shared $600 daily-stop sizing budget is not the binding cap."""
    from test_engine import SECRET
    rig = Rig(tmp_path)
    for i, sid in enumerate((C11, V3C, A6)):
        rig.clock.set_et(2027, 1, 6, 9, 36 + 5 * i, 2)
        ts = rig.clock().strftime("%Y-%m-%dT%H:%M:%S+0000")
        raw = ('{"secret":"%s","strategy_id":"%s","symbol":"MNQ1!","action":"entry_long","qty":1,'
               '"entry":21000.00,"stop":20960.00,"target":null,"price":21000.00,"timestamp":"%s"}' % (SECRET, sid, ts))
        r = rig.client.post("/webhook", content=raw, headers={"content-type": "application/json"})
        assert r.json()["status"] == "accepted", (sid, r.json())
    assert sorted(k[0] for k in rig.eng.positions) == [A6, C11, V3C]
    rig.client.__exit__(None, None, None)


def test_mixed_mes_mnq_exposure_cap_unchanged(tmp_path):
    """The MNQ-only 7.5 allowance does not loosen mixed MES+MNQ exposure (still 5.0)."""
    rig = Rig(tmp_path)
    rig.clock.set_et(2027, 1, 6, 9, 35, 2)
    _, a = rig.alert("entry_long", "MNQ1!", qty=2, entry=21000, stop=20990, strategy=C11)
    assert a["qty"] == 2
    rig.clock.set_et(2027, 1, 6, 9, 45, 2)
    _, b = rig.alert("entry_long", "MES", qty=1, entry=6000, stop=5990, strategy=V3C)
    assert b["status"] == "rejected" and b["binding"] == "max_total_mes_equiv", b
