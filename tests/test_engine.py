import pandas as pd

from kitebot.backtest import run_backtest, synthetic_data
from kitebot.config import RiskConfig
from kitebot.engine import SimEngine
from kitebot.risk import RiskManager
from kitebot.strategies import Entry, Strategy, make_strategy


class OneShot(Strategy):
    name, symbols, product = "oneshot", ["X"], "CNC"

    def __init__(self, stop, target=None):
        self.stop, self.target, self.done = stop, target, False

    def on_bar(self, t, hist, positions):
        if not self.done:
            self.done = True
            return [Entry("X", "BUY", self.stop, self.target, ref_price=100)]
        return []


def bars(rows):
    idx = pd.bdate_range("2024-01-01", periods=len(rows))
    return {"X": pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx).assign(volume=0)}


def run(strategy, data):
    return run_backtest(strategy, data, RiskConfig(), slippage_pct=0.0)


def test_fills_next_open_no_lookahead():
    res = run(OneShot(stop=90), bars([[100, 101, 99, 100], [105, 106, 104, 105], [105, 106, 104, 105]]))
    p = res["engine"].positions["X"]
    assert p.entry_price == 105 and p.entry_time == pd.Timestamp("2024-01-02")


def test_gap_through_stop_fills_at_open():
    res = run(OneShot(stop=95), bars([[100, 100, 100, 100], [100, 101, 99, 100], [90, 92, 88, 91]]))
    tr = res["trades"].iloc[0]
    assert tr.exit_price == 90 and tr.reason == "stop (gap)"


def test_stop_before_target_when_both_touched():
    res = run(OneShot(stop=95, target=105), bars([[100] * 4, [100, 100, 100, 100], [100, 106, 94, 100]]))
    assert res["trades"].iloc[0].reason == "stop"


def test_strategies_run_on_synthetic():
    for name in ["rsi2", "etf_momentum", "orb"]:
        st = make_strategy(name)
        data = synthetic_data(st.symbols, intraday=st.timeframe != "day", n=900 if st.timeframe == "day" else 75 * 20)
        res = run_backtest(st, data, RiskConfig())
        assert "end_equity" in res["stats"]


def test_mis_squared_off_each_day():
    st = make_strategy("orb")
    data = synthetic_data(st.symbols, intraday=True, n=75 * 30, seed=3)
    res = run_backtest(st, data, RiskConfig())
    tr = res["trades"]
    if not tr.empty:
        assert (pd.to_datetime(tr.entry_time).dt.date == pd.to_datetime(tr.exit_time).dt.date).all()
    assert not res["engine"].positions or res["engine"].stopped


def test_monthly_fixed_cost_deducted():
    st = make_strategy("rsi2")
    data = synthetic_data(st.symbols, n=300)
    a = run_backtest(st, data, RiskConfig(), monthly_fixed_cost=0)["stats"]
    b = run_backtest(st, data, RiskConfig(max_drawdown_pct=99), monthly_fixed_cost=100)["stats"]
    assert b["fixed_costs_paid"] > 0
