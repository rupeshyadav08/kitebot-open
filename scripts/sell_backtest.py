"""Backtest of hedged option SELLING setups on Nifty, last ~60 days of Yahoo 5-minute data.
Paper research only: no broker, no orders. Prices come from the bot's Black-Scholes model with that
day's India VIX and its 1% spread, so the model has no volatility risk premium (real sold options are
usually priced a little richer than what happens), which makes selling look somewhat worse than reality.

Every position is a spread: a sold option plus a bought one WIDTH points further out, so the worst
loss is fixed. Same filters as the buy setup: range 9:15-9:45 at least 40 points, opening gap <= 0.8%.
Each setup is also run NAKED (sold option only, no hedge; margin about Rs 1.3 lakh per lot).
  S1  breakout credit spread: on the first finished 15-min close beyond the range, sell the spread on
      the OTHER side (breakout up -> sell a put spread with the short strike at or below the range low;
      down -> call spread at or above the range high). Exit on a 15-min close beyond the far side of
      the range, at a loss of STOP_MULT x credit, or at TAKE x credit profit.
  S2  range-day iron condor: if there is no breakout by 11:00, sell a put spread below the range low and
      a call spread above the range high. Exit on any 15-min close outside the range, at the stop, or
      at the profit take.
Each is run two ways: "i" closes at 15:15 the same day, "e" holds to 15:15 on expiry day
(an overnight hold, which needs the spread margin overnight).
"""
from __future__ import annotations

import math
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from kitebot import options_bot as O  # noqa: E402
from orb_backtest import load  # noqa: E402

U = "NIFTY"
ACCOUNT = 30000.0
MIN_RANGE = 40.0
WIDTH = 100.0          # points between the sold and the bought strike
STOP_MULT = 1.0        # stop when the loss equals 1x the credit (spread costs 2x credit to close)
TAKE = 0.5             # take profit at 50% of the credit
CONDOR_TIME = time(11, 0)
EXIT_T = time(15, 15)


def leg_px(kind, strike, exp, spot, vix, t):
    return O.model_premium(U, kind, strike, exp, spot, vix, t)


def credit_open(legs, exp, spot, vix, t):
    """Credit received: sell shorts at the bid, buy longs at the ask."""
    c = 0.0
    for kind, k, side in legs:
        p = leg_px(kind, k, exp, spot, vix, t)
        c += p * (1 - O.SPREAD) if side < 0 else -p * (1 + O.SPREAD)
    return c


def cost_close(legs, exp, spot, vix, t):
    """What closing costs: buy shorts back at the ask, sell longs at the bid."""
    c = 0.0
    for kind, k, side in legs:
        p = leg_px(kind, k, exp, spot, vix, t)
        c += p * (1 + O.SPREAD) if side < 0 else -p * (1 - O.SPREAD)
    return max(c, 0.0)


NAKED_MARGIN = 130000.0   # rough SPAN+exposure margin per naked Nifty lot (one side); a strangle ~ same + a bit
NAKED = False


def put_spread(lo):
    s = math.floor(lo / 50) * 50
    return [("PE", s, -1)] if NAKED else [("PE", s, -1), ("PE", s - WIDTH, +1)]


def call_spread(hi):
    s = math.ceil(hi / 50) * 50
    return [("CE", s, -1)] if NAKED else [("CE", s, -1), ("CE", s + WIDTH, +1)]


def run(day, bars, prev_close, vix_of, setup, hold):
    day_bars = bars[bars.index.date == day]
    rng = day_bars[day_bars.index.time < time(9, 45)]
    if len(rng) < 6:
        return None
    lo, hi = float(rng["low"].min()), float(rng["high"].max())
    gap = (float(day_bars["open"].iloc[0]) / prev_close - 1) * 100
    if hi - lo < MIN_RANGE or abs(gap) > O.GAP_PCT:
        return None
    q = day_bars["close"].resample("15min").last().dropna()
    entry = None
    for ts, c in q.items():
        end = ts + pd.Timedelta(minutes=15)
        if ts.time() < time(9, 45):
            continue
        broke = c > hi or c < lo
        if setup == "S1":
            if end.time() > O.LAST_ENTRY:
                break
            if broke:
                entry = (end, float(c), put_spread(lo) if c > hi else call_spread(hi), "up" if c > hi else "down")
                break
        else:
            if broke:
                break
            if end.time() >= CONDOR_TIME:
                entry = (end, float(c), put_spread(lo) + call_spread(hi), "range")
                break
    if entry is None:
        return None
    t0, spot0, legs, why_in = entry
    t0 = t0.to_pydatetime()
    exp = O.expiry_of(U, t0)
    credit = credit_open(legs, exp, spot0, vix_of(t0.date()), t0)
    if credit <= 1.0:
        return None
    last_day = exp if hold == "e" else t0.date()
    after = bars[(bars.index >= pd.Timestamp(t0)) & (bars.index.date <= last_day)]
    if after.empty or (hold == "e" and after.index[-1].date() < exp):
        return None   # expiry not reached inside the data yet
    stop_cost, take_cost = credit * (1 + STOP_MULT), credit * (1 - TAKE)
    out_px, why, t_out = None, "", None
    last_bucket = None
    for ts, bar in after.iterrows():
        t = ts.to_pydatetime() + timedelta(minutes=5)
        vx = vix_of(t.date())
        worst = max(cost_close(legs, exp, float(bar["low"]), vx, t), cost_close(legs, exp, float(bar["high"]), vx, t))
        if worst >= stop_cost:
            out_px, why, t_out = stop_cost, "stop", t
            break
        best = min(cost_close(legs, exp, float(bar["low"]), vx, t), cost_close(legs, exp, float(bar["high"]), vx, t))
        if best <= take_cost:
            out_px, why, t_out = take_cost, "take 50%", t
            break
        bucket = ts.floor("15min")
        if t.date() == t0.date() and t >= (bucket + pd.Timedelta(minutes=15)).to_pydatetime() and bucket != last_bucket:
            last_bucket = bucket
            c = float(bar["close"])
            bad = (why_in == "up" and c < lo) or (why_in == "down" and c > hi) or (why_in == "range" and (c < lo or c > hi))
            if bad:
                out_px, why, t_out = cost_close(legs, exp, c, vx, t), "range broken", t
                break
        if t.date() == last_day and t.time() >= EXIT_T:
            out_px, why, t_out = cost_close(legs, exp, float(bar["close"]), vx, t), "expiry exit" if hold == "e" else "15:15 exit", t
            break
    if out_px is None:
        t_out = after.index[-1].to_pydatetime()
        out_px, why = cost_close(legs, exp, float(after["close"].iloc[-1]), vix_of(t_out.date()), t_out), "data end"
    lot = O.UNDERLYINGS[U]["lot"]
    n_legs = len(legs)
    gross = (credit - out_px) * lot
    ch = n_legs * (O.charges(max(credit, 1) * lot / n_legs, "sell") + O.charges(max(out_px, 1) * lot / n_legs, "buy"))
    risk = NAKED_MARGIN * (1.15 if setup == "S2" else 1) if NAKED else WIDTH * lot - credit * lot
    return {"day": day.isoformat(), "why_in": why_in, "legs": "/".join(f"{k:.0f}{kd}{'s' if sd < 0 else 'b'}" for kd, k, sd in legs),
            "in": t0.strftime("%H:%M"), "credit": round(credit, 2), "out": round(out_px, 2), "why": why,
            "out_t": t_out.strftime("%m-%d %H:%M"), "risk": round(risk), "net": round(gross - ch, 2)}


def main():
    global NAKED
    bars, daily = load()
    df = bars[U]
    d = daily[U]["close"]
    vixd = daily["VIX"]["close"]

    def vix_of(day):
        v = vixd[vixd.index.date <= day]
        return float(v.iloc[-1])

    print("SELL_BACKTEST_START")
    for naked, setup, hold in [(n, s, h) for n in (False, True) for s in ("S1", "S2") for h in ("i", "e")]:
        NAKED = naked
        if True:
            trades = []
            for day in sorted(set(df.index.date)):
                if day >= datetime.now().date():
                    continue
                prev = d[d.index.date < day]
                if prev.empty or vixd[vixd.index.date <= day].empty:
                    continue
                r = run(day, df, float(prev.iloc[-1]), vix_of, setup, hold)
                if r:
                    trades.append(r)
            name = setup + hold + (" naked" if naked else " hedged")
            print(f"\n== {name} ==")
            eq, peak, dd = ACCOUNT, ACCOUNT, 0.0
            for r in trades:
                eq += r["net"]; peak = max(peak, eq); dd = min(dd, eq - peak)
                print(f"{r['day']} {r['why_in']:<5} {r['legs']:<28} in {r['in']} cr {r['credit']:>6} out {r['out_t']} @{r['out']:>6} "
                      f"{r['why']:<12} risk {r['risk']:>6} net {r['net']:+9.2f}")
            n = len(trades)
            if not n:
                print(f"SUMMARY {name}: no trades"); continue
            wins = [r for r in trades if r["net"] > 0]
            losses = [r for r in trades if r["net"] <= 0]
            print(f"SUMMARY {name}: trades {n}, win rate {len(wins) / n:.0%}, net Rs {sum(r['net'] for r in trades):+,.0f}, "
                  f"avg win Rs {sum(r['net'] for r in wins) / max(len(wins), 1):+,.0f}, "
                  f"avg loss Rs {sum(r['net'] for r in losses) / max(len(losses), 1):+,.0f}, "
                  f"worst Rs {min(r['net'] for r in trades):+,.0f}, max drawdown Rs {dd:,.0f}, "
                  f"avg {'margin' if naked else 'max loss'} Rs {sum(r['risk'] for r in trades) / n:,.0f}")
    print("SELL_BACKTEST_END")


if __name__ == "__main__":
    main()
