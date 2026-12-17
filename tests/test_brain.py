from datetime import datetime, timedelta

import numpy as np

from kitebot import brain as B
from kitebot import options_bot as O
from kitebot.brain import Plan, State, tick
from tests.test_agent import DAY, buy as stock_buy, daily_bars, intraday
from tests.test_options_bot import bars as idx_bars, buy as opt_buy, daily as idx_daily


class U:
    input_tokens = output_tokens = 1


class Resp:
    def __init__(self, parsed=None):
        self.stop_reason, self.content, self.parsed_output, self.usage = "end_turn", [], parsed, U()


class Client:
    def __init__(self, plans):
        outer = self
        self.plans, self.calls = list(plans), []

        class M:
            def create(self, **kw):
                outer.calls.append(kw["model"]); return Resp()

            def parse(self, **kw):
                outer.calls.append(kw["model"])
                # the last plan repeats, so a Sonnet buy idea and Opus's check agree
                return Resp(outer.plans.pop(0) if len(outer.plans) > 1 else (outer.plans[0] if outer.plans else Plan()))
        self.messages = M()


def run(st, now, plan=None, client=None, stock_path=None, nifty_path=None):
    return tick(st, intraday(now), daily_bars(), idx_bars(DAY, now, nifty_path), idx_daily(DAY), 13.0, now,
                client=client or Client([plan or Plan()]))


def test_one_account_buys_option_and_stock_within_limits():
    st = State()
    now = DAY.replace(hour=11)
    plan = Plan(option_buys=[opt_buy(lots=50, strikes_otm=2)], stock_buys=[stock_buy()], view="v")
    rep = run(st, now, plan)
    kinds = sorted(p["type"] for p in rep["opened"])
    assert kinds == ["option", "stock"]
    opt = next(iter(st.options.values()))
    assert opt["qty"] * opt["entry"] <= B.MAX_TRADE_PCT * B.START_CAPITAL + 1
    stk = next(iter(st.stocks.values()))
    assert stk["qty"] * stk["entry"] - stk["loan"] <= B.MAX_TRADE_PCT * B.START_CAPITAL + 1   # margin used
    assert st.cash > 0 and abs(st.equity() - B.START_CAPITAL) < 200


def test_max_three_positions_and_quick_check_cannot_sell():
    st = State()
    now = DAY.replace(hour=11)
    plan = Plan(option_buys=[opt_buy(lots=1, strikes_otm=0, stop_pct=70, target_pct=200),
                             opt_buy(lots=1, strikes_otm=0, kind="PE", stop_pct=70, target_pct=200)],
                stock_buys=[stock_buy(), stock_buy(sym="S2")])
    run(st, now, plan)
    assert len(st.options) + len(st.stocks) <= 3
    later = now + timedelta(minutes=15)
    i = next(iter(st.options))
    cl = Client([Plan(option_exits=[O.OptExit(id=i, reason="nervous")])])
    rep = run(st, later, client=cl)
    assert i in st.options and cl.calls[-1] == B.SMALL_MODEL and rep["rejected"]


def test_rules_exit_stock_at_target_and_record_type():
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan(stock_buys=[stock_buy()]))
    sym = next(iter(st.stocks))
    later = now + timedelta(minutes=30)
    bars = intraday(later)
    df = bars[sym]
    df.loc[df.index > now, "high"] = st.stocks[sym]["target"] * 1.01
    rep = tick(st, bars, daily_bars(), idx_bars(DAY, later), idx_daily(DAY), 13.0, later, client=Client([Plan()]))
    assert rep["closed"] and rep["closed"][0]["type"] == "stock" and st.trades[-1]["net"] > 0
    assert abs(st.cash - st.equity()) < 1e-6


def test_two_losses_end_the_day():
    st = State()
    now = DAY.replace(hour=11)
    st.day = now.date().isoformat()
    st.trades = [{"type": "stock", "symbol": s, "opened": f"{st.day}T09:45", "closed": f"{st.day}T10:30", "net": -100.0,
                  "entry": 1, "exit": 1, "reason": "stop"} for s in ("S1", "S2")]
    cl = Client([Plan(stock_buys=[stock_buy()])])
    rep = run(st, now, client=cl)
    assert not rep["opened"] and not cl.calls and "losing" in rep["skipped"]


def test_research_calls_reserved_for_afternoon():
    st = State()
    morning = DAY.replace(hour=12, minute=45)
    st.day, st.day_start_equity = morning.date().isoformat(), st.equity()
    st.calls = {"big": B.MAX_BIG_CALLS - B.LATE_RESERVE, "small": 0}
    cl = Client([Plan()])
    run(st, morning, client=cl)
    assert not cl.calls                                   # morning budget used up
    afternoon = DAY.replace(hour=13, minute=15)
    cl = Client([Plan()])
    run(st, afternoon, client=cl)
    assert cl.calls and set(cl.calls) <= {B.BIG_MODEL, B.SCOUT_MODEL}    # reserve available after 13:00


def _orb_path(i, n):
    # flat to 9:45 (range +-0), breakout +0.6% by 10:00, then back inside the range
    return np.where(i < 6, 0.0, np.where(i < 12, 0.006, -0.0005))


def test_failed_breakout_exits_option(monkeypatch):
    monkeypatch.setattr(O, "MIN_RANGE_PCT", 0.0)      # the fixture's opening range is small; this tests the exit
    monkeypatch.setattr(O, "TREND_FILTER", False)     # the fixture's daily trend is arbitrary; this tests the exit
    st = State()
    now = DAY.replace(hour=10, minute=0)
    plan = Plan(option_buys=[opt_buy(lots=1, strikes_otm=1, stop_pct=60, target_pct=200)])
    rep = tick(st, intraday(now), daily_bars(), idx_bars(DAY, now, _orb_path), idx_daily(DAY), 13.0, now,
               client=Client([plan]))
    assert rep["opened"] and rep["opened"][0].get("or_range")
    later = DAY.replace(hour=10, minute=45)
    rep = tick(st, intraday(later), daily_bars(), idx_bars(DAY, later, _orb_path), idx_daily(DAY), 13.0, later,
               client=Client([Plan()]))
    assert not st.options and "failed breakout" in rep["closed"][0]["exit_reason"]


class FakeQuotes:
    def __init__(self, bid):
        self.bid = bid

    def prices(self, keys):
        return {k: {"bid": self.bid, "ask": self.bid} for k in keys}


def test_five_minute_watch_sells_at_stop(tmp_path):
    from kitebot import brain_run as BR
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan(option_buys=[opt_buy(lots=1, strikes_otm=2, stop_pct=30, target_pct=60)]))
    p = next(iter(st.options.values()))
    BR.send = lambda *a, **k: None
    got = BR.watch(None, st, tmp_path / "b.json", FakeQuotes(p["stop"] - 1), sleep=lambda s: None,
                   clock=lambda: now + timedelta(minutes=5))
    assert got and not st.options and "5-min watch" in got[0]["exit_reason"]


def test_orb_needs_a_finished_close_beyond_the_range():
    st = State()
    early = DAY.replace(hour=9, minute=55)          # the 9:45-10:00 candle is still forming
    plan = Plan(option_buys=[opt_buy(lots=1, strikes_otm=1, stop_pct=60, target_pct=200)])
    rep = tick(st, intraday(early), daily_bars(), idx_bars(DAY, early, _orb_path), idx_daily(DAY), 13.0, early,
               client=Client([plan]))
    assert not rep["opened"] and "not confirmed" in rep["rejected"][0][1]
    snap = O.snapshot(idx_bars(DAY, early, _orb_path), idx_daily(DAY), 13.0, early)
    assert len(snap["NIFTY"]["last_15m_closes"]) == 2      # 9:15 and 9:30 only


def test_flat_and_nothing_new_waits_45_minutes_between_research_calls():
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan())
    assert st.calls["big"] == 1
    cl = Client([Plan()])
    rep = run(st, now + timedelta(minutes=15), client=cl)
    assert not cl.calls and "no new setup" in rep["skipped"]
    cl = Client([Plan()])
    run(st, now + timedelta(minutes=45), client=cl)
    assert cl.calls


def test_api_cost_is_estimated_from_usage():
    class Use:
        input_tokens, output_tokens = 1_000_000, 100_000
        cache_creation_input_tokens = cache_read_input_tokens = 0

        class server_tool_use:
            web_search_requests = 10
    assert abs(B.cost_usd("claude-opus-5-5", Use()) - (4.0 + 2.0 + 0.10)) < 1e-9


def test_sonnet_scouts_and_opus_decides_buys():
    st = State()
    now = DAY.replace(hour=11)
    cl = Client([Plan(stock_buys=[stock_buy()])])
    rep = run(st, now, client=cl)
    assert B.SCOUT_MODEL in cl.calls and cl.calls[-1] == B.BIG_MODEL and rep["opened"]
    st2 = State()
    cl = Client([Plan(stock_buys=[stock_buy()]), Plan()])     # Opus says no
    rep = run(st2, now, client=cl)
    assert not rep["opened"] and cl.calls[-1] == B.BIG_MODEL


def test_stock_margin_is_chosen_per_trade():
    from kitebot import agent as A
    base = dict(symbol="X", setup="s", stop=90, target=120, max_minutes=60, expected_move_pct=5, reason="r")
    assert A.leverage_for(A.AgentBuy(horizon="intraday", **base)) == A.MIS_LEVERAGE
    assert A.leverage_for(A.AgentBuy(horizon="intraday", margin=1, **base)) == 1
    assert A.leverage_for(A.AgentBuy(horizon="intraday", margin=3, **base)) == 3
    assert A.leverage_for(A.AgentBuy(horizon="swing", margin=5, **base)) == A.MTF_LEVERAGE


def test_evening_review_updates_lessons_and_prompt():
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan(view="Nifty inside its range, no trade"))
    assert st.views and "inside its range" in st.views[-1]
    out = B.Reflection(lessons=["Skip ORB when the range is under 80 points and VIX is under 12"], review="Quiet day.")
    review = B.reflect(st, client=Client([out]), now=DAY.replace(hour=16, minute=20))
    assert review == "Quiet day." and st.lessons and st.reflections[DAY.date().isoformat()]
    assert B.reflect(st, client=Client([out]), now=DAY.replace(hour=16, minute=30)) is None   # once a day
    seen = []
    c = Client([Plan()])
    orig = c.messages.parse
    c.messages.parse = lambda **kw: (seen.append(kw["messages"][0]["content"]), orig(**kw))[1]
    run(st, DAY.replace(hour=12), client=c)
    assert any("Skip ORB when the range is under 80 points" in p for p in seen)


def test_quote_recorder_writes_real_bid_ask(tmp_path):
    from datetime import date
    from types import SimpleNamespace
    from kitebot import brain_run as BR

    class Q:
        expiries = {"NIFTY": [date(2026, 11, 24), date(2026, 12, 1), date(2026, 12, 8)]}

        def prices(self, keys):
            return {k: {"bid": 10.0, "ask": 10.5, "last": 10.2} for k in keys[:6]}

    now = DAY.replace(hour=11)
    bars = idx_bars(DAY, now, None)
    n = BR.record_quotes(SimpleNamespace(reports_dir=tmp_path), now, Q(), bars)
    rows = (tmp_path / "option_quotes" / f"{now.date().isoformat()}.csv").read_text().splitlines()
    assert n == 6 and rows[0].startswith("time,spot") and len(rows) == 7 and ",10.0,10.5," in rows[1]
    assert BR.record_quotes(SimpleNamespace(reports_dir=tmp_path), now, None, bars) == 0


def test_after_exit_paths_from_recorded_quotes(tmp_path):
    from types import SimpleNamespace
    from kitebot import brain_run as BR
    st = State()
    st.trades = [{"type": "option", "underlying": "NIFTY", "kind": "PE", "strike": 25550, "expiry": "2026-12-01",
                  "qty": 65, "exit": 235.65, "closed": "2026-11-23T11:30", "exit_reason": "failed breakout"}]
    d = tmp_path / "option_quotes"; d.mkdir()
    (d / "2026-11-23.csv").write_text("time,spot,expiry,strike,kind,bid,ask,last\n"
                                      "11:30,25618,2026-12-01,25550,PE,236.15,236.85,237\n"
                                      "12:00,25508,2026-12-01,25550,PE,285.15,285.8,285\n"
                                      "14:30,25560,2026-12-01,25550,PE,250.0,251.0,250\n"
                                      "14:45,25560,2026-12-01,25550,PE,999.0,999.0,999\n")
    out = BR.after_exit_paths(SimpleNamespace(reports_dir=tmp_path), st, DAY.replace(year=2026, month=11, day=23, hour=16))
    assert out[0]["best_bid_after"] == 285.15 and out[0]["bid_at_time_exit"] == 250.0
    assert out[0]["rs_if_held_to_time_exit"] == round((250.0 - 235.65) * 65)


def test_no_research_calls_on_nse_holiday(tmp_path):
    from types import SimpleNamespace
    from kitebot import brain_run as BR
    c = Client([Plan()])
    rep = BR.run(SimpleNamespace(state_dir=tmp_path, reports_dir=tmp_path), now=datetime(2026, 11, 24, 11, 0),
                 client=c, fetch=lambda d: 1 / 0, quotes=None, watch_on=False)
    assert rep["skipped"] == "NSE holiday" and not c.calls


def test_refused_buy_is_written_into_the_note_for_the_evening_review(monkeypatch):
    monkeypatch.setattr(O, "MIN_RANGE_PCT", 0.0)
    monkeypatch.setattr(O, "TREND_FILTER", False)
    st = State()
    now = DAY.replace(hour=10, minute=0)
    plan = Plan(view="taking one ATM call", option_buys=[opt_buy(lots=1, strikes_otm=1, stop_pct=5, target_pct=200)])
    rep = tick(st, intraday(now), daily_bars(), idx_bars(DAY, now, _orb_path), idx_daily(DAY), 13.0, now,
               client=Client([plan]))
    assert rep["rejected"] and not st.options
    assert "CODE REFUSED" in st.views[-1] and "stop must be" in st.views[-1]


def _watch1(st, q, t):
    return B.quick_watch(st, q, t)


class HighQuotes:
    """Bid below target, but the option traded through the target between checks; candles unavailable."""
    def __init__(self, bid, high):
        self.bid, self.high = bid, high

    def prices(self, keys):
        return {k: {"bid": self.bid, "ask": self.bid, "last": self.bid, "high": self.high} for k in keys}

    def option_bars(self, *a, **k):
        return None


def test_traded_high_through_target_books_target_when_candles_fail():
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan(option_buys=[opt_buy(lots=1, strikes_otm=2, stop_pct=30, target_pct=60)]))
    i, p = next(iter(st.options.items()))
    below = p["target"] * 0.95
    assert not _watch1(st, HighQuotes(below, p["entry"] * 1.1), now + timedelta(minutes=5))   # first sight: level only
    assert i in st.options
    got = _watch1(st, HighQuotes(below, p["target"] + 5), now + timedelta(minutes=10))
    assert got and not st.options and got[0]["exit"] == p["target"] and "traded high" in got[0]["exit_reason"]


def test_day_high_from_before_entry_is_not_counted():
    st = State()
    now = DAY.replace(hour=11)
    run(st, now, Plan(option_buys=[opt_buy(lots=1, strikes_otm=2, stop_pct=30, target_pct=60)]))
    i, p = next(iter(st.options.items()))
    q = HighQuotes(p["entry"], p["target"] + 50)       # morning high above the target, made before the entry
    assert not _watch1(st, q, now + timedelta(minutes=5))
    assert not _watch1(st, q, now + timedelta(minutes=10))      # no NEW high, so no exit
    assert i in st.options
