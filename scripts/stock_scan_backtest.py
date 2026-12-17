"""Backtest of smart_bot's same-day stock setup on the last ~60 days of Yahoo 5-minute data:
the whole Nifty 100 versus a fixed 15-stock watchlist. Paper research only.

Signal (the bot's free scan, long only): on a finished 15-minute bar between 9:45 and 14:30,
  unusual volume (volume so far >= 2.5x normal for the time of day and up >= 1.5% on the day), or
  a 20-day-high breakout on >= 1.5x volume.
Trade: buy at that close + 0.05% slippage, stop -1.1%, target +2.2%, else sell at 15:15.
Size: 3% of a Rs 30,000 account at risk (Rs 900), so about Rs 80k of stock on 5x MIS margin.
At most one trade a day (the first signal; ties go to the higher volume), like the bot's single slot.
"""
from __future__ import annotations

import os
import sys
from datetime import time

import pandas as pd
import yfinance as yf

WATCH = ("HDFCBANK ICICIBANK SBIN AXISBANK FEDERALBNK BAJFINANCE TMPV M&M MARUTI RELIANCE INFY LT "
         "BHARTIARTL TATASTEEL SUNPHARMA").split()
STOP, TARGET, RISK_RS, SLIP, COST = 0.011, 0.022, 900.0, 0.0005, 0.0004


def load(symbols):
    t = [s + ".NS" for s in symbols]
    m5 = yf.download(t, period="60d", interval="5m", group_by="ticker", progress=False, auto_adjust=False, threads=True)
    d1 = yf.download(t, period="1y", interval="1d", group_by="ticker", progress=False, auto_adjust=False, threads=True)
    bars, daily = {}, {}
    for s, tk in zip(symbols, t):
        try:
            b = m5[tk].rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
            d = d1[tk].rename(columns=str.lower)[["open", "high", "low", "close", "volume"]].dropna()
        except KeyError:
            continue
        if b.empty or len(d) < 60:
            continue
        b.index = b.index.tz_convert("Asia/Kolkata").tz_localize(None) if b.index.tz is not None else b.index
        d.index = pd.to_datetime(d.index).tz_localize(None) if getattr(d.index, "tz", None) else pd.to_datetime(d.index)
        bars[s], daily[s] = b, d
    return bars, daily


def signals(s, b, d):
    out = []
    for day in sorted(set(b.index.date)):
        today = b[b.index.date == day]
        prev = d[d.index.date < day]
        if len(prev) < 25 or len(today) < 10:
            continue
        pc = float(prev["close"].iloc[-1]); avgv = float(prev["volume"].iloc[-20:].mean())
        hi20 = float(prev["high"].iloc[-20:].max())
        q = today.resample("15min").agg({"close": "last", "volume": "sum"}).dropna()
        cumv = q["volume"].cumsum()
        for ts, row in q.iterrows():
            end = ts + pd.Timedelta(minutes=15)
            if ts.time() < time(9, 45) or end.time() > time(14, 30):
                continue
            mins = (end - pd.Timestamp(f"{day} 09:15")).seconds / 60
            rv = float(cumv.loc[ts]) / max(1.0, avgv * mins / 375)
            c = float(row["close"]); ret = (c / pc - 1) * 100
            if (rv >= 2.5 and ret >= 1.5) or (c > hi20 and rv >= 1.5):
                out.append((day, end, s, c, rv))
                break
    return out


def trade(b, day, t0, px):
    entry = px * (1 + SLIP)
    stop, tgt = entry * (1 - STOP), entry * (1 + TARGET)
    seg = b[(b.index >= t0) & (b.index.date == day)]
    exit_px, why = None, "15:15"
    for ts, bar in seg.iterrows():
        if bar["low"] <= stop:
            exit_px, why = min(stop, float(bar["open"])), "stop"; break
        if bar["high"] >= tgt:
            exit_px, why = tgt, "target"; break
        if (ts + pd.Timedelta(minutes=5)).time() >= time(15, 15):
            exit_px = float(bar["close"]); break
    if exit_px is None:
        exit_px = float(seg["close"].iloc[-1]) if len(seg) else entry
    exit_px *= (1 - SLIP)
    qty = RISK_RS / (entry * STOP)
    net = qty * (exit_px - entry) - COST * qty * (entry + exit_px)
    return round(net, 2), why


def run(name, syms, bars, daily):
    sig = [x for s in syms if s in bars for x in signals(s, bars[s], daily[s])]
    by_day = {}
    for x in sorted(sig, key=lambda x: (x[0], x[1], -x[4])):
        by_day.setdefault(x[0], x)
    res = []
    for day, x in sorted(by_day.items()):
        net, why = trade(bars[x[2]], day, x[1], x[3])
        res.append((day, x[2], x[1].strftime("%H:%M"), why, net))
    print(f"\n== {name}: {len([s for s in syms if s in bars])} stocks with data ==")
    for r in res:
        print(f"{r[0]} {r[1]:<12} in {r[2]} {r[3]:<7} net {r[4]:+8.0f}")
    n = len(res); w = sum(r[4] > 0 for r in res); tot = sum(r[4] for r in res)
    alln = [trade(bars[x[2]], x[0], x[1], x[3])[0] for x in sig]
    print(f"SUMMARY {name}: one-a-day trades {n}, win rate {w / max(n, 1):.0%}, net Rs {tot:+,.0f}, "
          f"avg Rs {tot / max(n, 1):+,.0f} | every signal: {len(alln)} trades, "
          f"win {sum(v > 0 for v in alln) / max(len(alln), 1):.0%}, avg Rs {sum(alln) / max(len(alln), 1):+,.0f}")


def main():
    uni = pd.read_csv(os.environ.get("UNIVERSE_CSV", "data/universe_nifty100.csv"))["Symbol"].tolist()
    syms = sorted(set(uni) | set(WATCH))
    bars, daily = load(syms)
    print("STOCK_BACKTEST_START")
    run("Nifty 100", [s for s in uni], bars, daily)
    run("Watchlist 15", WATCH, bars, daily)
    print("STOCK_BACKTEST_END")


if __name__ == "__main__":
    main()
