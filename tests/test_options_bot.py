from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from kitebot import options_bot as O
from kitebot.options_bot import OptBuy, OptExit, OptPlan, State, tick

TUE = datetime(2026, 11, 3)     # Nifty weekly expiry day
WED = datetime(2026, 11, 4)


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
                return Resp(outer.plans.pop(0) if outer.plans else OptPlan())
        self.messages = M()


def bars(day: datetime, upto: datetime, nifty_path=None):
    idx = pd.date_range(datetime.combine(day.date(), O.OPEN), upto, freq="5min")
    n = len(idx)
    out = {}
    for und, base in (("NIFTY", 25000.0), ("BANKNIFTY", 56000.0)):
        c = np.full(n, base)
        if und == "NIFTY" and nifty_path is not None:
            c = base * (1 + nifty_path(np.arange(n), n))
        out[und] = pd.DataFrame({"open": c, "high": c * 1.0002, "low": c * 0.9998, "close": c, "volume": 0.0}, index=idx)
    return out


def daily(day):
    idx = pd.bdate_range(end=day - timedelta(days=1), periods=40)
    return {u: pd.DataFrame({"open": b, "high": b, "low": b, "close": b, "volume": 0.0}, index=idx)
            for u, b in (("NIFTY", 25000.0), ("BANKNIFTY", 56000.0))}


def buy(**kw):
    d = dict(underlying="NIFTY", kind="CE", strikes_otm=3, lots=5, stop_pct=30, target_pct=60, max_minutes=120,
             reason="test")
    d.update(kw)
    return OptBuy(**d)


def test_expiries():
    assert O.expiry_for("NIFTY", date(2026, 11, 3)) == date(2026, 11, 3)          # Tuesday
    assert O.expiry_for("NIFTY", date(2026, 11, 3), datetime(2026, 11, 3, 15, 20).time()) == date(2026, 11, 9)
    assert O.expiry_for("NIFTY", date(2026, 11, 5)) == date(2026, 11, 9)
    assert O.expiry_for("BANKNIFTY", date(2026, 11, 5)) == date(2026, 11, 23)     # last Tuesday 24 Nov is a holiday
    assert O.expiry_for("BANKNIFTY", date(2026, 11, 25)) == date(2026, 12, 29)


def test_black_scholes_sane():
    ce = O.bs_price(25000, 25000, 7 / 365, 0.14, "CE")
    pe = O.bs_price(25000, 25000, 7 / 365, 0.14, "PE")
    assert 150 < ce < 250 and 120 < pe < 230                                       # about 0.8% of spot
    assert O.bs_price(25000, 25500, 7 / 365, 0.14, "CE") < ce
    # put-call parity
    assert abs((ce - pe) - (25000 - 25000 * np.exp(-0.065 * 7 / 365))) < 0.01


def test_charges():
    c = O.charges(10000, "sell")
    assert 20 < c < 40      # Rs 20 + STT Rs 10 + exch ~3.5 + GST


def test_buy_sizes_to_cash_and_hits_target():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    cl = Client([OptPlan(buys=[buy(lots=50)])])
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=cl)
    assert len(rep["opened"]) == 1
    p = rep["opened"][0]
    cost = p["qty"] * p["entry"]
    assert p["qty"] % 65 == 0 and cost <= O.MAX_TRADE_PCT * O.START_CAPITAL < cost + p["entry"] * 65 + 30   # capped at 40%
    # index rallies 1.5% over the next hour -> the ATM call should hit +60%
    later = now + timedelta(minutes=60)
    rally = lambda i, n: np.where(i > n - 13, 0.015 * (i - (n - 13)) / 12, 0)
    rep2 = tick(st, bars(WED, later, rally), daily(WED), 13.0, later, client=Client([]))
    assert rep2["closed"] and rep2["closed"][0]["exit_reason"] == "target"
    assert rep2["closed"][0]["net"] > 0
    assert abs(st.cash - st.equity()) < 1e-6 and not st.positions


def test_stop_and_books_balance():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=2)])]))
    entry_cost = sum(p["qty"] * p["entry"] + p["entry_charges"] for p in st.positions.values())
    later = now + timedelta(minutes=45)
    drop = lambda i, n: np.where(i > n - 10, -0.012 * (i - (n - 10)) / 9, 0)
    rep = tick(st, bars(WED, later, drop), daily(WED), 13.0, later, client=Client([]))
    t = rep["closed"][0]
    assert t["exit_reason"] == "stop" and t["net"] < 0
    assert abs((st.cash - O.START_CAPITAL) - t["net"]) < 0.05
    assert abs(t["net"] - (t["qty"] * t["exit"] - entry_cost - O.charges(t["qty"] * t["exit"], "sell"))) < 0.05


def test_rules_reject_bad_buys():
    st = State(cash=60000.0)
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    plan = OptPlan(buys=[buy(stop_pct=90), buy(target_pct=20), buy(strikes_otm=20),
                         buy(underlying="BANKNIFTY", lots=1), buy(kind="PE", lots=1), buy(lots=1)])
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([plan]))
    assert len(rep["opened"]) == 2                       # max 2 positions
    reasons = " ".join(w for _, w in rep["rejected"])
    assert "stop" in reasons and "target" in reasons and "strike" in reasons and "options are off" in reasons
    late = datetime.combine(WED.date(), datetime(2026, 1, 1, 14, 50).time())
    st2 = State()
    rep = tick(st2, bars(WED, late), daily(WED), 13.0, late, client=Client([OptPlan(buys=[buy()])]))
    assert not rep["opened"]


def test_expiry_day_forced_exit_and_claude_exit(monkeypatch):
    monkeypatch.setattr(O, "MIN_DAYS_LEFT", 0)          # force a same-day expiry buy to test the 15:15 exit
    monkeypatch.setattr(O, "OPT_TIME_EXIT", datetime(2026, 1, 1, 15, 15).time())
    st = State()
    now = datetime.combine(TUE.date(), datetime(2026, 1, 1, 11, 0).time())
    tick(st, bars(TUE, now), daily(TUE), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1, max_minutes=900, stop_pct=70, target_pct=200)])]))
    assert st.positions
    p = next(iter(st.positions.values()))
    assert p["expiry"] == "2026-11-03" and p["deadline"].endswith("15:15")
    at = datetime.combine(TUE.date(), datetime(2026, 1, 1, 15, 15).time())
    rep = tick(st, bars(TUE, at), daily(TUE), 13.0, at, client=Client([]))
    assert not st.positions and rep["closed"]
    # a cheap review cannot sell early (rules decide); a research call can
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1)])]))
    pid = next(iter(st.positions))
    st.calls["big"] = O.MAX_BIG_CALLS
    later = now + timedelta(minutes=15)
    cl = Client([OptPlan(exits=[OptExit(id=pid, reason="momentum gone")], buys=[buy()])])
    rep = tick(st, bars(WED, later), daily(WED), 13.0, later, client=cl)
    assert not rep["closed"] and pid in st.positions and not rep["opened"]
    assert cl.calls[-1][1] == O.SMALL_MODEL
    st.calls["big"], st.last_big = 0, ""
    st.last_big = (later - timedelta(minutes=60)).isoformat(timespec="minutes")
    later2 = later + timedelta(minutes=15)
    cl = Client([OptPlan(exits=[OptExit(id=pid, reason="momentum gone")])])
    rep = tick(st, bars(WED, later2), daily(WED), 13.0, later2, client=cl)
    assert rep["closed"][0]["exit_reason"].startswith("claude") and cl.calls[-1][1] == O.BIG_MODEL


def test_busted_stops_trading():
    st = State(cash=20.0)
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    cl = Client([OptPlan(buys=[buy()])])
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=cl)
    assert st.status == "busted" and not cl.calls and not rep["opened"]


def test_run_writes_state_and_message(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from kitebot import options_run as R
    sent = []
    monkeypatch.setattr(R, "send", lambda text: sent.append(text) or True)
    s = SimpleNamespace(state_dir=tmp_path, reports_dir=tmp_path, data_dir=tmp_path)
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    fetch = lambda d, t: (bars(WED, now), daily(WED), 13.0)
    R.run(s, now=now, client=Client([OptPlan(buys=[buy(lots=1)], view="trend day")]), fetch=fetch)
    assert (tmp_path / "options.json").exists() and (tmp_path / "options_trades.json").exists()
    assert sent and "Bought 1 lot (65) NIFTY" in sent[0]
    eod = datetime.combine(WED.date(), datetime(2026, 1, 1, 15, 26).time())
    R.run(s, now=eod, client=Client([]), fetch=lambda d, t: (bars(WED, eod), daily(WED), 13.0))
    assert "day summary" in sent[-1]


def test_sources_are_recorded_and_linked(monkeypatch):
    from types import SimpleNamespace as NS
    from kitebot.sources import search_urls
    from kitebot import options_run as R
    hit = NS(type="web_search_tool_result", content=[NS(url="https://www.sebi.gov.in/x", title="SEBI circular"),
                                                     NS(url="https://www.moneycontrol.com/y", title="Market live")])
    assert [u["url"] for u in search_urls(NS(content=[hit, hit]))] == ["https://www.sebi.gov.in/x", "https://www.moneycontrol.com/y"]

    class C(Client):
        def __init__(self, plans):
            super().__init__(plans)
            outer, create = self, self.messages.create

            def with_search(**kw):
                r = create(**kw)
                r.content = [hit]
                return r
            self.messages.create = with_search
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=C([OptPlan(buys=[buy(lots=1)])]))
    assert rep["opened"][0]["sources"][0]["url"] == "https://www.sebi.gov.in/x"
    msg = R.message(rep, st, False)
    assert 'href="https://www.sebi.gov.in/x"' in msg
    assert "sebi.gov.in" in O.SYSTEM


def test_feeds_parse_and_digest(monkeypatch, tmp_path):
    import json as _j
    import time as _t
    from email.utils import formatdate
    from kitebot import feeds as F
    now = formatdate(_t.time())
    rss = f"<rss><channel><item><title>Nifty ends higher</title><link>https://mc/x</link><pubDate>{now}</pubDate></item>" \
          f"<item><title>Old news</title><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item></channel></rss>".encode()
    red = _j.dumps({"data": {"children": [{"data": {"title": "Is Nifty going to 25k?", "created_utc": _t.time(),
                                                      "permalink": "/r/x/1", "score": 50, "num_comments": 9}},
                                            {"data": {"title": "Rules", "stickied": True}}]}}).encode()

    atom = (f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Is Nifty going to 25k?</title>'
            f'<updated>{_t.strftime("%Y-%m-%dT%H:%M:%S+00:00", _t.gmtime())}</updated><link href="https://r/x"/></entry></feed>').encode()

    def fake_get(url, timeout=8.0):
        if "livemint" in url:
            raise TimeoutError()
        return atom if "reddit" in url else rss
    monkeypatch.setattr(F, "_get", fake_get)
    items, status = F.collect()
    assert status["Livemint"].startswith("failed") and status["Economic Times"] == "1 headlines"
    assert any(k.startswith("Reddit") and "RSS" in v for k, v in status.items())
    assert not any(i["title"] == "Old news" for i in items)
    monkeypatch.setenv("KITEBOT_FEEDS", "1")
    d = F.digest(tmp_path)
    assert "Nifty ends higher" in d and "mood only" in d and "Is Nifty going to 25k?" in d
    monkeypatch.setenv("KITEBOT_FEEDS", "0")
    assert F.digest(tmp_path) == ""


def test_expiry_moves_back_on_nse_holiday():
    from datetime import date, time
    from kitebot.options_bot import expiry_for
    assert expiry_for("NIFTY", date(2026, 11, 5)) == date(2026, 11, 9)       # Tue 10 Nov is a holiday
    assert expiry_for("NIFTY", date(2026, 11, 9), time(15, 20)) == date(2026, 11, 17)
    assert expiry_for("BANKNIFTY", date(2026, 11, 5)) == date(2026, 11, 23)  # last Tue 24 Nov is a holiday


def test_holding_spaces_out_research_calls():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1, strikes_otm=3)])]))
    assert st.positions and st.calls["big"] == 1
    t2 = now + timedelta(minutes=15)
    cl = Client([OptPlan()])
    tick(st, bars(WED, t2), daily(WED), 13.0, t2, client=cl)
    assert st.calls == {"big": 1, "small": 1} and all(m == O.SMALL_MODEL for _, m in cl.calls)
    t3 = now + timedelta(minutes=45)
    tick(st, bars(WED, t3), daily(WED), 13.0, t3, client=Client([OptPlan()]))
    assert st.calls["big"] == 2


def test_small_review_cannot_sell_and_invalidation_exits():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1, strikes_otm=3, invalidation=24990)])]))
    (i, p), = st.positions.items()
    assert p["invalidation"] == 24990
    t2 = now + timedelta(minutes=15)
    rep = tick(st, bars(WED, t2), daily(WED), 13.0, t2, client=Client([OptPlan(exits=[OptExit(id=i, reason="meh")])]))
    assert i in st.positions and not rep["closed"] and rep["rejected"]
    t3 = now + timedelta(minutes=45)
    drop = lambda k, n: np.where(k >= n - 4, -0.0008, 0.0)         # last bars dip to ~24980
    rep = tick(st, bars(WED, t3, nifty_path=drop), daily(WED), 13.0, t3, client=Client([OptPlan()]))
    assert rep["closed"] and rep["closed"][0]["exit_reason"].startswith("idea invalidated")


def test_no_buys_right_after_big_gap():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 9, 45).time())
    d = daily(WED)
    for u in d:
        d[u]["close"] = d[u]["close"] / 1.02            # yesterday 2% lower -> today opened with a gap
    rep = tick(st, bars(WED, now), d, 13.0, now, client=Client([OptPlan(buys=[buy(lots=1)])]))
    assert not rep["opened"] and "gap" in rep["rejected"][0][1]


def test_no_buying_expiry_0_or_1_day_away_and_far_strikes():
    st = State()
    now = datetime.combine(TUE.date(), datetime(2026, 1, 1, 11, 0).time())     # Nifty expiry day
    rep = tick(st, bars(TUE, now), daily(TUE), 13.0, now,
               client=Client([OptPlan(buys=[buy(lots=1, strikes_otm=2), buy(lots=1, strikes_otm=6, kind="PE")])]))
    assert rep["opened"][0]["expiry"] != TUE.date().isoformat()
    assert any("out of the money" in why for _, why in rep["rejected"])
    assert rep["opened"][0]["deadline"][11:] <= "14:30"


def test_expiry_rule_counts_trading_days():
    assert O.trading_days_between(date(2026, 11, 6), date(2026, 11, 9)) == 1     # Fri -> Mon
    assert O.trading_days_between(date(2026, 11, 12), date(2026, 11, 17)) == 3   # Thu -> Tue
    fri = datetime(2026, 11, 13, 10, 0)
    assert O.expiry_of("NIFTY", fri) == date(2026, 11, 17)                         # Tue is 2 trading days away


def test_gap_day_breakout_only_in_gap_direction():
    now = datetime(2026, 11, 18, 10, 30)
    snap = {"vix": 13.0, "NIFTY": {"spot": 25000.0, "opening_range_30m": [25050.0, 25150.0],
                                   "last_15m_closes": [25010.0], "open_gap_pct": -1.2}}
    # gap down, close below the range low: a put is fine, a call against the gap is not
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="PE", strikes_otm=1, lots=1)]), State(cash=60000.0), snap, now)
    assert ok and not rej
    snap["NIFTY"].update(spot=25200.0, last_15m_closes=[25190.0])
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="CE", strikes_otm=1, lots=1)]), State(cash=60000.0), snap, now)
    assert not ok and "gap's direction" in rej[0][1]


def test_quiet_day_range_breakout_rejected():
    now = datetime(2026, 11, 18, 10, 30)
    snap = {"vix": 13.0, "NIFTY": {"spot": 25100.0, "opening_range_30m": [25000.0, 25050.0],
                                   "last_15m_closes": [25080.0], "open_gap_pct": 0.1}}
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="CE", strikes_otm=1, lots=1)]), State(cash=60000.0), snap, now)
    assert not ok and "quiet day" in rej[0][1]


def test_snapshot_has_prior_day_and_5day_levels():
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 30).time())
    snap = O.snapshot(bars(WED, now), daily(WED), 13.0, now)
    x = snap["NIFTY"]
    assert x["prev_day_high"] >= x["prev_day_low"] and x["high_5d"] >= x["prev_day_high"] and x["low_5d"] <= x["prev_day_low"]


def test_lock_profit_raises_stop_after_40pct():
    p = {"entry": 250.0, "stop": 150.0}
    O.lock_profit(p, 340.0)
    assert p["stop"] == 150.0          # +36%: not yet
    O.lock_profit(p, 350.0)
    assert p["stop"] == 300.0          # +40% reached: stop locks +20%
    O.lock_profit(p, 280.0)
    assert p["stop"] == 300.0          # never lowered


def test_breakout_against_20day_trend_or_high_vix_rejected():
    now = datetime(2026, 11, 18, 10, 30)
    base = {"spot": 25200.0, "opening_range_30m": [25050.0, 25150.0], "last_15m_closes": [25190.0], "open_gap_pct": 0.1}
    up = {"vix": 13.0, "NIFTY": {**base, "prev_close": 25100.0, "sma20_daily": 25000.0}}
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="CE", strikes_otm=1, lots=1)]), State(cash=60000.0), up, now)
    assert ok and not rej                                       # call with the trend
    down = {"vix": 13.0, "NIFTY": {**base, "prev_close": 24900.0, "sma20_daily": 25000.0}}
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="CE", strikes_otm=1, lots=1)]), State(cash=60000.0), down, now)
    assert not ok and "against the trend" in rej[0][1]
    O.MAX_VIX = 16.0
    hot = {"vix": 17.5, "NIFTY": {**base, "prev_close": 25100.0, "sma20_daily": 25000.0}}
    _, ok, rej = O.enforce(OptPlan(buys=[buy(kind="CE", strikes_otm=1, lots=1)]), State(cash=60000.0), hot, now)
    assert not ok and "VIX" in rej[0][1]
    O.MAX_VIX = 0.0


def test_sma20_leaves_out_todays_unfinished_bar():
    import pandas as pd
    from datetime import datetime
    now = datetime(2026, 12, 1, 11, 0)
    idx = pd.bdate_range(end="2026-12-01", periods=25)
    d = pd.DataFrame({"close": [100.0] * 24 + [500.0]}, index=idx)     # today's partial bar is far away
    assert O._sma20(d, now) == 100.0
    assert O._sma20(d.iloc[:-1], now) == 100.0                          # same answer when today is absent
    assert O._sma20(d.iloc[-10:], now) is None
