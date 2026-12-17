from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from kitebot import agent as A
from kitebot.agent import AgentBuy, AgentPlan, AgentSell, State, enforce, tick

DAY = datetime(2026, 11, 3)          # a Tuesday
SYMS = [f"S{i}" for i in range(6)] + ["NIFTYBEES"]


class U:
    input_tokens, output_tokens = 100, 50


class Resp:
    def __init__(self, parsed=None):
        self.stop_reason, self.content, self.parsed_output, self.usage = "end_turn", [], parsed, U()


class Client:
    def __init__(self, plans):
        outer = self
        self.plans, self.calls = list(plans), []

        class M:
            def create(self, **kw):
                outer.calls.append(("create", kw["model"]))
                return Resp()

            def parse(self, **kw):
                outer.calls.append(("parse", kw["model"]))
                return Resp(outer.plans.pop(0) if outer.plans else AgentPlan())
        self.messages = M()


def daily_bars(trend=0.001):
    idx = pd.bdate_range(end=DAY - timedelta(days=1), periods=260)
    out = {}
    for i, s in enumerate(SYMS):
        c = 100 * np.exp(np.cumsum(np.full(len(idx), trend)))
        out[s] = pd.DataFrame({"open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1e6}, index=idx)
    return out


def intraday(upto: datetime, spike="S3"):
    idx = pd.date_range(datetime.combine(DAY.date(), A.OPEN), upto, freq="5min")
    out = {}
    for s in SYMS:
        base = 100 * np.exp(0.001 * 259)
        c = np.full(len(idx), base)
        v = np.full(len(idx), 1e6 / 75)
        if s == spike:
            c = base * (1 + np.linspace(0, 0.04, len(idx)))
            v = v * 4
        out[s] = pd.DataFrame({"open": c, "high": c * 1.001, "low": c * 0.999, "close": c, "volume": v}, index=idx)
    return out


def hold_flat(bars, sym, after, price):
    df = bars[sym]
    df.loc[df.index > after, ["open", "high", "low", "close"]] = price
    return bars


def buy(sym="S3", px=None, **kw):
    px = px or 100 * np.exp(0.001 * 259) * 1.04
    d = dict(symbol=sym, horizon="intraday", setup="volume breakout", stop=px * 0.99, target=px * 1.03,
             max_minutes=120, expected_move_pct=2.0, reason="test")
    d.update(kw)
    return AgentBuy(**d)


def test_scan_flags_the_spike():
    now = DAY.replace(hour=11)
    c = A.scan(intraday(now), daily_bars(), now, set())
    assert c and c[0]["symbol"] == "S3"


def test_tick_buys_then_stop_and_same_day_close(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    st = State()
    now = DAY.replace(hour=11)
    cl = Client([AgentPlan(buys=[buy()], view="test view")])
    rep = tick(st, intraday(now), daily_bars(), now, client=cl)
    assert [o["symbol"] for o in rep["opened"]] == ["S3"]
    assert cl.calls[0][1] == A.BIG_MODEL                      # entries use the big model with search
    p = st.positions["S3"]
    assert p["product"] == "MIS" and p["deadline"] <= DAY.replace(hour=13).isoformat(timespec="minutes")
    risk = p["qty"] * (p["entry"] - p["stop"])
    assert risk <= 10000 * A.RISK["intraday"] + 1             # same-day risk limit
    # later the price drops through the stop on a 5-minute bar
    later = DAY.replace(hour=11, minute=30)
    bars = intraday(later)
    s3 = bars["S3"]
    s3.loc[s3.index > now, ["low"]] = p["stop"] * 0.99
    rep2 = tick(st, bars, daily_bars(), later, client=Client([]))
    assert rep2["closed"] and rep2["closed"][0]["reason"] == "stop" and "S3" not in st.positions
    t = st.trades[0]
    assert t["net"] == pytest.approx(t["gross"] - t["charges"], abs=0.02) and t["net"] < 0
    assert st.equity() == pytest.approx(10000 + t["net"], abs=0.02)


def test_same_day_positions_close_at_1515():
    st = State()
    now = DAY.replace(hour=14)
    tick(st, intraday(now), daily_bars(), now, client=Client([AgentPlan(buys=[buy(max_minutes=600)])]))
    assert "S3" in st.positions
    late = DAY.replace(hour=15, minute=16)
    bars = hold_flat(intraday(late), "S3", now, st.positions["S3"]["entry"])
    rep = tick(st, bars, daily_bars(), late, client=Client([]))
    assert rep["closed"][0]["reason"] == "15:15 same-day close" and not st.positions


def test_enforce_rules():
    st = State()
    px = 100.0
    now = DAY.replace(hour=11)
    prices = {"S1": px, "S2": px, "S4": px, "S5": px}
    plan = AgentPlan(buys=[
        buy("S1", px, stop=99, target=100.5),                                   # reward < 1.5x risk
        buy("S2", px, stop=99, target=103, expected_move_pct=0.01),            # no edge after costs
        buy("S4", px, stop=99, target=103),                                     # ok
        buy("S5", px, stop=101, target=103),                                    # stop above price
    ])
    sells, buys, rej = enforce(plan, st, prices, now, market_up=True)
    assert [b[0].symbol for b in buys] == ["S4"]
    why = dict(rej)
    assert "reward" in why["S1"] and "charges" in why["S2"] and "stop/target" in why["S5"]
    _, buys2, rej2 = enforce(AgentPlan(buys=[buy("S4", px, stop=99, target=103)]), st, prices,
                             DAY.replace(hour=14, minute=50), True)
    assert not buys2 and "too late" in rej2[0][1]
    # swing trades risk 2%, halved in a downtrend
    _, b_up, _ = enforce(AgentPlan(buys=[buy("S4", px, stop=95, target=110, horizon="swing", expected_move_pct=8)]), st, prices, now, True)
    _, b_dn, _ = enforce(AgentPlan(buys=[buy("S4", px, stop=95, target=110, horizon="swing", expected_move_pct=8)]), st, prices, now, False)
    assert b_dn[0][1] < b_up[0][1]


def test_losing_setups_get_switched_off():
    st = State()
    st.trades = [{"setup": "News gap", "horizon": "scalp", "net": -5.0}] * A.SCORE_MIN_TRADES
    _, buys, rej = enforce(AgentPlan(buys=[buy("S4", 100, stop=99, target=103, horizon="scalp", setup="news gap")]),
                           st, {"S4": 100}, DAY.replace(hour=11), True)
    assert not buys and "switched off" in rej[0][1]


def test_budget_daily_loss_and_closed_market():
    st = State()
    now = DAY.replace(hour=11)
    st.day, st.calls = DAY.date().isoformat(), {"big": A.MAX_BIG_CALLS, "small": 0}
    cl = Client([AgentPlan(buys=[buy()])])
    rep = tick(st, intraday(now), daily_bars(), now, client=cl)
    assert cl.calls == [] and not rep["opened"]              # out of large-model calls today
    st2 = State(cash=9300.0)
    st2.day, st2.day_start_equity = DAY.date().isoformat(), 10000.0
    rep = tick(st2, intraday(now), daily_bars(), now, client=Client([AgentPlan(buys=[buy()])]))
    assert "daily loss" in rep["skipped"]
    assert tick(State(), {}, {}, DAY.replace(hour=8), client=None)["skipped"] == "market closed"
    assert tick(State(), {}, {}, datetime(2026, 11, 7, 11), client=None)["skipped"] == "market closed"


def test_claude_sell_and_small_model_review():
    st = State()
    now = DAY.replace(hour=11)
    px = A.scan(intraday(now), daily_bars(), now, set())[0]["last"]
    tick(st, intraday(now), daily_bars(), now,
         client=Client([AgentPlan(buys=[buy(px=px, horizon="swing", stop=px * 0.95, target=px * 1.15, expected_move_pct=6)])]))
    assert st.positions["S3"]["product"] == "CNC" and st.positions["S3"]["deadline"] is None
    st.calls["big"] = A.MAX_BIG_CALLS                         # only holdings reviews left
    later = DAY.replace(hour=12)
    bars = hold_flat(intraday(later), "S3", now, st.positions["S3"]["entry"] * 1.03)
    cl = Client([AgentPlan(sells=[AgentSell(symbol="S3", reason="momentum faded")], buys=[buy("S1")])])
    rep = tick(st, bars, daily_bars(), later, client=cl)
    assert cl.calls[-1][1] == A.SMALL_MODEL
    assert rep["closed"][0]["reason"].startswith("claude: momentum faded") and not rep["opened"]


def test_run_end_to_end(tmp_path, monkeypatch):
    from kitebot.agent_run import run
    from kitebot.config import Settings
    from tests.test_stock_momentum import CFG
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    monkeypatch.setattr("kitebot.universe.load_universe", lambda settings: (SYMS[:-1], "test"))
    now = DAY.replace(hour=11)
    rep = run(s, now=now, client=Client([AgentPlan(buys=[buy()])]), fetch=lambda syms, d, t: (intraday(now), daily_bars()))
    assert rep["opened"] and (s.state_dir / "agent.json").exists()
    eod = DAY.replace(hour=15, minute=26)
    rep = run(s, now=eod, client=Client([]), fetch=lambda syms, d, t: (intraday(eod, spike="none"), daily_bars()))
    assert (s.state_dir / f"agent_eod_{DAY.date()}").exists()
    assert (s.reports_dir / "agent_trades.json").exists()


def test_mis_margin_books_balance(monkeypatch):
    monkeypatch.setattr(A, "MIS_LEVERAGE", 5.0)
    st = State()
    b = AgentBuy(symbol="S1", horizon="intraday", setup="t", stop=95, target=110, max_minutes=60,
                 expected_move_pct=5, reason="r")
    A.open_pos(st, b, 200, 100.0, DAY.replace(hour=10))       # Rs 20,000 position on Rs 10,000
    p = st.positions["S1"]
    assert p["loan"] == 16000.0 and 5900 < st.cash < 6000
    st.last_prices["S1"] = 100.0
    assert abs(st.equity() - (10000 - p["entry_charges"])) < 0.01
    t = A.close_pos(st, "S1", 102.0, DAY.replace(hour=11), "target")
    assert abs((st.cash - 10000) - t["net"]) < 0.02 and t["net"] > 300


def test_swing_mtf_interest_and_index_etf_scan(monkeypatch):
    monkeypatch.setattr(A, "MTF_LEVERAGE", 2.0)
    st = State()
    b = AgentBuy(symbol="S1", horizon="swing", setup="t", stop=95, target=110, max_minutes=0,
                 expected_move_pct=5, reason="r")
    A.open_pos(st, b, 100, 100.0, DAY.replace(hour=10))
    assert st.positions["S1"]["loan"] == 5000.0 and st.positions["S1"]["product"] == "CNC"
    t = A.close_pos(st, "S1", 105.0, (DAY + timedelta(days=5)).replace(hour=11), "target")
    assert t["charges"] > 5000 * 0.0004 * 5                    # 5 days of MTF interest included
    assert abs((st.cash - 10000) - t["net"]) < 0.02
    # an index ETF is flagged on an index-sized move
    now = DAY.replace(hour=11)
    bars = intraday(now, spike="NIFTYBEES")
    for s_ in list(bars):
        if s_ != "NIFTYBEES":
            bars.pop(s_)
    c = A.scan(bars, daily_bars(), now, set())
    assert c and c[0]["symbol"] == "NIFTYBEES" and any("index ETF" in t for t in c[0]["tags"])
