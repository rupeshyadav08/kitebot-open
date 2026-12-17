import math

import pandas as pd
import pytest

from kitebot.backtest import run_backtest, synthetic_data
from kitebot.charges import round_trip
from kitebot.config import RiskConfig, Settings
from kitebot.engine import SimEngine
from kitebot.paper import paper_once
from kitebot.risk import RiskManager
from kitebot.strategies import Entry, Exit, MoveStop, Position, StockMomentum

CFG = RiskConfig(starting_capital=10000, max_open_positions=2, max_position_value_pct=50, max_order_value_inr=20000)
STOCKS = [f"S{i}" for i in range(12)]


def universe(n=900, seed=0):
    data = {}
    for i, s in enumerate(STOCKS):
        data.update({s: synthetic_data([s], n=n, seed=seed + i, drift=0.0002 + 0.0001 * i)[s]})
    data.update(synthetic_data(["NIFTYBEES"], n=n, seed=seed + 99, drift=0.0006))
    return data


def strat(**kw):
    kw.setdefault("min_adv_cr", 0)
    kw.setdefault("max_price", 1e9)
    return StockMomentum(symbols=STOCKS, **kw)


def test_backtest_runs_and_respects_limits():
    res = run_backtest(strat(), universe(), CFG, slippage_pct=0.05)
    eng, trades = res["engine"], res["trades"]
    assert len(trades) > 0
    assert max(len(eng.positions), 0) <= 2
    # every entry is worth at most half the equity at that time, and never over Rs 20,000
    eq = res["equity"]
    for _, tr in trades.iterrows():
        before = eq[eq.index < tr["entry_time"]]
        cap = (before.iloc[-1] if len(before) else 10000) * 0.5
        assert tr["qty"] * tr["entry_price"] <= min(cap * 1.01, 20000)


def test_entries_only_on_first_bar_of_week():
    data = universe()
    st = strat()
    res = run_backtest(st, data, CFG, slippage_pct=0.0)
    idx = data["NIFTYBEES"].index
    prev = {t: idx[i - 1] for i, t in enumerate(idx) if i}
    for t in res["trades"]["entry_time"]:
        signal_bar = prev[t]  # entries fill at the bar after the signal
        before = prev.get(signal_bar)
        assert before is None or signal_bar.isocalendar()[:2] != before.isocalendar()[:2]


def test_no_lookahead_signals_identical_with_truncated_data():
    data = universe(n=700, seed=5)
    full = strat().prepare(data)
    idx = data["NIFTYBEES"].index
    for cut in (400, 500, 650):
        t = idx[cut]
        trunc = strat().prepare({s: df.loc[:t] for s, df in data.items()})
        a = strat().on_bar(t, {s: df.loc[:t] for s, df in full.items()}, {})
        b = strat().on_bar(t, trunc, {})
        assert [(type(x), x.symbol, round(getattr(x, "stop", 0), 6)) for x in a] == \
               [(type(x), x.symbol, round(getattr(x, "stop", 0), 6)) for x in b]


def test_market_filter_blocks_new_entries():
    data = universe(n=700)
    nb = data["NIFTYBEES"].copy()
    nb[["open", "high", "low", "close"]] = nb[["open", "high", "low", "close"]].values[::-1]  # falling market
    data["NIFTYBEES"] = nb
    st = strat()
    prepared = st.prepare(data)
    for t in nb.index[300:]:
        sigs = st.on_bar(t, {s: df.loc[:t] for s, df in prepared.items()}, {})
        mk = prepared["NIFTYBEES"].loc[t]
        if not mk["close"] > mk["sma_trend"]:
            assert not any(isinstance(x, Entry) for x in sigs)


def test_trailing_stop_only_rises():
    rm = RiskManager(CFG)
    eng = SimEngine(strat(), rm)
    t0 = pd.Timestamp("2024-01-01")
    eng.positions["S1"] = Position("S1", 1, 10, 100.0, t0, stop=90.0)
    eng.strategy.on_bar = lambda t, h, p: [MoveStop("S1", 95.0)]
    eng.step(t0, {}, {})
    assert eng.positions["S1"].stop == 95.0
    eng.strategy.on_bar = lambda t, h, p: [MoveStop("S1", 92.0)]
    eng.step(t0 + pd.Timedelta(days=1), {}, {})
    assert eng.positions["S1"].stop == 95.0


@pytest.mark.parametrize("equity", [10000, 13000, 60000])
@pytest.mark.parametrize("entry,stop", [(240.0, 228.0), (1450.0, 1390.0), (2480.0, 2300.0), (75.0, 71.0)])
def test_sizing_never_exceeds_2pct_or_half_equity(entry, stop, equity):
    rm = RiskManager(CFG, product="CNC")
    qty, _ = rm.size_entry("X", entry, stop, equity, equity, 0, "CNC")
    if qty:
        loss = qty * (entry - stop) + round_trip(qty * entry, qty * stop, "CNC", "X").total
        assert loss <= equity * 0.02 + 1e-6
        assert qty * entry <= min(equity * 0.5, 20000)


def test_profits_are_reinvested():
    rm = RiskManager(CFG, product="CNC")
    small, _ = rm.size_entry("X", 100.0, 97.0, 10000, 10000, 0, "CNC")
    big, _ = rm.size_entry("X", 100.0, 97.0, 12000, 12000, 0, "CNC")
    assert big > small


def test_paper_places_no_orders(tmp_path):
    class NoOrders:
        def __getattr__(self, name):
            raise AssertionError(f"paper mode touched the broker: {name}")
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    data = universe(n=800)
    eng = None
    for n in range(700, 800, 7):
        eng = paper_once(s, strat(), kite=NoOrders(), data={k: v.iloc[:n] for k, v in data.items()})
    assert eng.last_t == data["NIFTYBEES"].index[797]


def test_live_refuses_stock_momentum(tmp_path, monkeypatch):
    from kitebot import __main__ as m
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="paper/backtest only"):
        m.main(["live", "--strategy", "stock_momentum", "--confirm-live"])


def test_daily_rebalance_trades_more_often_than_weekly():
    data = universe()
    w = run_backtest(strat(), data, CFG, slippage_pct=0.05)["trades"]
    d = run_backtest(strat(rebalance="daily"), data, CFG, slippage_pct=0.05)["trades"]
    assert len(d) >= len(w)
    with pytest.raises(ValueError):
        strat(rebalance="hourly")
