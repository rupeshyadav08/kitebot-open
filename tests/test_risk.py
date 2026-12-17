from kitebot.config import RiskConfig
from kitebot.risk import RiskManager


def rm(**kw):
    r = RiskManager(RiskConfig(**kw))
    r.on_new_day("2026-01-01", 3000)
    return r


def test_per_trade_loss_includes_charges():
    r = rm()
    qty, why = r.size_entry("X", 100, 97, equity=3000, buying_power=3000, n_open=0)
    assert why == "ok" and qty > 0
    from kitebot.charges import round_trip
    worst = qty * 3 + round_trip(qty * 100, qty * 97, "CNC").total
    assert worst <= 60.0 + 1e-9


def test_too_small_when_charges_exceed_budget():
    r = rm(max_loss_per_trade_pct=0.5)   # Rs 15 budget < Rs 15.34 DP charge
    qty, why = r.size_entry("X", 100, 99, 3000, 3000, 0)
    assert qty == 0 and "too small" in why


def test_max_positions_and_value_cap():
    r = rm(max_open_positions=1)
    assert r.size_entry("X", 100, 90, 3000, 3000, 1)[0] == 0
    qty, _ = rm(max_order_value_inr=1000).size_entry("X", 100, 99.9, 3000, 3000, 0)
    assert qty * 100 <= 1000


def test_daily_loss_halt_and_drawdown():
    r = rm()
    assert r.update_equity(2860) is None               # -4.67%: still inside the 5% limit
    r2 = rm()
    assert r2.update_equity(2900) is None
    assert r2.update_equity(2850) == "daily_loss"
    assert r2.size_entry("X", 100, 99, 2850, 2850, 0)[0] == 0
    r3 = rm()
    r3.on_new_day("2026-01-02", 2450)
    assert r3.update_equity(2400) == "drawdown"
    r3.on_new_day("2026-01-03", 2400)
    assert r3.size_entry("X", 100, 99, 2400, 2400, 0)[0] == 0   # permanent


def test_daily_room_limits_new_trade():
    r = rm()
    r.update_equity(2900)                 # down 100 today, only 50 of daily budget left
    qty, _ = r.size_entry("X", 100, 98, 2900, 2900, 0)
    assert qty * 2 <= 50


def test_kill_switch(tmp_path):
    k = tmp_path / "KILL"
    r = RiskManager(RiskConfig(), kill_file=k)
    assert r.size_entry("X", 100, 99, 3000, 3000, 0)[0] > 0
    k.write_text("on")
    assert r.size_entry("X", 100, 99, 3000, 3000, 0) == (0, "kill switch is on")
