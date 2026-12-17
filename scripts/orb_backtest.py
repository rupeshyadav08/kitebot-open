"""Backtest of smart_bot's main option setup (opening-range breakout) on the last ~60 days of
Yahoo 5-minute data. Paper research only: no broker, no orders.

Rules simulated (one trade per index per day, first signal only):
  - range = 9:15-9:45 high/low; skip the day if the range is under 40 Nifty points (90 Bank Nifty)
    or the opening gap is above 0.8%
  - entry on the first FINISHED 15-minute close beyond the range, until 14:45
  - premium from the bot's own Black-Scholes model with that day's India VIX, plus its 1% spread
Variants:
  A  single ATM lot, stop -30%, target +60%, exit after 2 finished 15-min closes back inside the range,
     time exit 14:30 (the bot as of 12 Nov)
  B  same, but the old exit: only the other side of the range (no failed-breakout exit)
  C  debit spread: buy ATM, sell 4 strikes further out (200 Nifty points / 400 Bank Nifty points),
     stop at -50% of the debit, target +80%, same failed-breakout and 14:30 exits
  D  as A, but entry needs 2 consecutive finished 15-min closes beyond the range
  E  as A, but the breakout close must be at least 0.15% beyond the range edge
  F  as A, plus gap days (> 0.8%): trade only in the gap's direction, from 10:15
  G  as A, plus a fallback: if the 30-min range gives no signal, use the 9:15-10:15 range from 10:15
  H  F and G together
  K  the bot today: F + skip quiet days (opening range under 0.3%)
  I  K, but a failed breakout needs closes at least 0.1% back inside the range
  J  K, but a failed breakout needs 3 closes back inside (not 2)
  L  K with no failed-breakout exit (stop, target, 14:30 only)
  M  K with the time exit at 15:00 instead of 14:30
  N  K with the time exit at 13:30
WARNING: the option prices here are too kind to same-day option BUYING. The pricing clock spreads time
decay over 24 hours, but real options lose most of it in market hours. See "Is it profitable?" in the README.
Prints one line per trade and a summary per variant, on a Rs 30,000 account, 1 lot per trade.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kitebot import options_bot as O  # noqa: E402

ACCOUNT = float(os.environ.get("ACCOUNT", "30000"))
BARS_CSV = os.environ.get("BARS_CSV")   # e.g. Angel 1-year Nifty 5-min file: Nifty only
SIZE_PCT = float(os.environ.get("SIZE_PCT", "0.5"))   # compounding: lots = 50% of equity / one lot's cost
MAX_LOTS = int(os.environ.get("MAX_LOTS", "20"))
MIN_RANGE = {"NIFTY": 40.0, "BANKNIFTY": 90.0}
WIDTH_STEPS = 4
BUFFER_PCT = 0.15
VARIANTS = sys.argv[1] if len(sys.argv) > 1 else "UWXYZa"
BOT = "IJKLMNPQRSTUVWXYZabcdefghi"          # the bot as of 23 Nov: gap-direction (F) + quiet-day filter (range >= 0.3%)


def load():
    tick = {u: O.UNDERLYINGS[u]["ticker"] for u in O.UNDERLYINGS}
    bars = {}
    if BARS_CSV:
        tick = {"NIFTY": tick["NIFTY"]}
        df = pd.read_csv(BARS_CSV, parse_dates=["date"]).set_index("date")[["open", "high", "low", "close"]].astype(float)
        bars["NIFTY"] = df[(df.index.time >= time(9, 15)) & (df.index.time < time(15, 30))]
    for u, t in ({} if BARS_CSV else tick).items():
        df = yf.download(t, period="60d", interval="5m", progress=False, auto_adjust=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.rename(columns=str.lower)[["open", "high", "low", "close"]].dropna()
        idx = df.index.tz_convert("Asia/Kolkata").tz_localize(None) if df.index.tz is not None else df.index
        df.index = idx
        bars[u] = df
    daily = {}
    for u, t in list(tick.items()) + [("VIX", O.VIX_TICKER)]:
        d = yf.download(t, period="2y" if BARS_CSV else "6mo", interval="1d", progress=False, auto_adjust=False)
        if isinstance(d.columns, pd.MultiIndex):
            d.columns = d.columns.get_level_values(0)
        d = d.rename(columns=str.lower)
        d.index = pd.to_datetime(d.index).tz_localize(None) if getattr(d.index, "tz", None) else pd.to_datetime(d.index)
        daily[u] = d
    return bars, daily


def value(u, kind, strike, short_strike, exp, spot, vix, t):
    v = O.model_premium(u, kind, strike, exp, spot, vix, t)
    if short_strike is not None:
        v -= O.model_premium(u, kind, short_strike, exp, spot, vix, t)
    return max(v, 0.05)


def _sr_feats(day_bars, pd_, r):
    """Support/resistance and candle features at entry: room to yesterday's / 5-day extreme, candle strength."""
    end = pd.Timestamp(f"{r['day']} {r['entry_t']}")
    c = day_bars[(day_bars.index >= end - pd.Timedelta(minutes=15)) & (day_bars.index < end)]
    o, h, l, cl = float(c["open"].iloc[0]), float(c["high"].max()), float(c["low"].min()), float(c["close"].iloc[-1])
    ph, pl = float(pd_["high"].iloc[-1]), float(pd_["low"].iloc[-1])
    h5, l5 = float(pd_["high"].iloc[-5:].max()), float(pd_["low"].iloc[-5:].min())
    up = r["kind"] == "CE"
    room1 = ((ph - cl) if up else (cl - pl)) / cl * 100
    room5 = ((h5 - cl) if up else (cl - l5)) / cl * 100
    span = max(h - l, 0.01)
    pos = ((cl - l) if up else (h - cl)) / span
    body = abs(cl - o) / span
    return f" room1 {room1:.3f} room5 {room5:.3f} cpos {pos:.3f} body {body:.3f}"


def run_day(u, day_bars, prev_close, vix, variant, ctx=None):
    ctx = ctx or {}
    rng_bars = day_bars[day_bars.index.time < time(9, 45)]
    if len(rng_bars) < 6:
        return None
    lo, hi = float(rng_bars["low"].min()), float(rng_bars["high"].max())
    gap = (float(day_bars["open"].iloc[0]) / prev_close - 1) * 100
    gap_dir = None
    if abs(gap) > O.GAP_PCT:
        if variant not in ("F", "H") + tuple(BOT):
            return None
        gap_dir = "CE" if gap > 0 else "PE"     # gap day: trade only in the gap's direction, from 10:15
    q = day_bars["close"].resample("15min").last().dropna()

    def first_signal(lo, hi, start, need=1, buf=0.0):
        run_side, run_n = None, 0
        for ts, c in q.items():
            end = ts + pd.Timedelta(minutes=15)
            if ts.time() < start or end.time() > O.LAST_ENTRY:
                continue
            side = "CE" if c > hi + buf else "PE" if c < lo - buf else None
            if gap_dir and side != gap_dir:
                side = None
            run_n = run_n + 1 if side and side == run_side else (1 if side else 0)
            run_side = side
            if side and run_n >= need:
                return (end.to_pydatetime(), float(c), side)
        return None

    entry = None
    if variant in BOT and (hi - lo) / lo * 100 < 0.3:
        return None
    if hi - lo >= MIN_RANGE[u]:
        buf = (hi + lo) / 2 * BUFFER_PCT / 100 if variant == "E" else 0.0
        entry = first_signal(lo, hi, O.GAP_WAIT if gap_dir else time(9, 45), 2 if variant == "D" else 1, buf)
    if entry is None and variant in ("G", "H"):
        r60 = day_bars[day_bars.index.time < time(10, 15)]
        lo, hi = float(r60["low"].min()), float(r60["high"].max())   # 60-minute range fallback
        entry = first_signal(lo, hi, time(10, 15))
    if entry is None:
        return None
    t0, spot0, kind = entry
    # day filters on top of U: b trend (20-day average), c cleared yesterday's extreme, d both, e trend + VIX < 16
    with_trend = ctx.get("ma20") is None or ((prev_close > ctx["ma20"]) == (kind == "CE"))
    cleared = ctx.get("ph") is None or (spot0 > ctx["ph"] if kind == "CE" else spot0 < ctx["pl"])
    if (variant in "bdefghi" and not with_trend) or (variant in "cd" and not cleared) or (variant == "e" and vix >= 16):
        return None
    exp = O.expiry_of(u, t0)
    k = O.atm(u, spot0)
    step = O.UNDERLYINGS[u]["step"]
    short = None
    if variant == "C":
        short = k + WIDTH_STEPS * step if kind == "CE" else k - WIDTH_STEPS * step
    fill = O.tick_round(value(u, kind, k, short, exp, spot0, vix, t0) * (1 + O.SPREAD))
    stop_pct, target_pct = (0.50, 0.80) if variant == "C" else (0.30, 0.60)
    if variant == "P":   # P: stop scaled to VIX (30% at VIX 14), target 2x stop
        stop_pct = min(max(0.30 * vix / 14, 0.15), 0.50); target_pct = 2 * stop_pct
    elif variant in "QRS":   # Q 40/80, R 20/40, S 30/90
        stop_pct, target_pct = {"Q": (0.40, 0.80), "R": (0.20, 0.40), "S": (0.30, 0.90)}[variant]
    elif variant in "TUVWXYZabcdefghi":   # 40/80 plus profit lock: T stop->entry at +40%, U stop->+20% at +40%, V trail 25% below peak from +30%
        stop_pct, target_pct = 0.40, {"f": 0.50, "g": 0.60, "h": 1.00, "i": 9.0}.get(variant, 0.80)   # b with other targets (i = none)
    stop, target = fill * (1 - stop_pct), fill * (1 + target_pct)
    up = kind == "CE"
    sgn = 1 if up else -1
    edge = hi if up else lo
    idx_tgt = None                  # chart-based target on the index (W-Z, a)
    if variant == "W":
        idx_tgt = edge + sgn * (hi - lo)            # measured move: range height added to the breakout
    elif variant == "X":
        idx_tgt = edge + sgn * 1.5 * (hi - lo)
    elif variant == "Y" and ctx.get("atr"):
        idx_tgt = spot0 + sgn * 0.8 * ctx["atr"]    # 0.8x the 14-day average daily range from entry
    elif variant == "Z":
        for lvl in ((ctx.get("ph"), ctx.get("h5")) if up else (ctx.get("pl"), ctx.get("l5"))):
            if lvl and sgn * (lvl - spot0) >= 0.3 * (hi - lo):
                idx_tgt = lvl - sgn * 0.0005 * lvl   # just before yesterday's / 5-day extreme
                break
    elif variant == "a":
        idx_tgt = edge + sgn * (hi - lo)            # sell half at the measured move, run the rest
    if idx_tgt is not None and variant != "a":
        target = fill * 10                          # premium target off: the index level decides
    half_px = None
    lot = O.UNDERLYINGS[u]["lot"]
    legs = 2 if variant == "C" else 1
    after = day_bars[day_bars.index >= pd.Timestamp(t0)]
    if after.empty:
        return None
    exit_px, why, t_exit = None, "", None
    inside = 0
    last_bucket = None
    for ts, bar in after.iterrows():
        t = ts.to_pydatetime() + timedelta(minutes=5)
        worst = bar["low"] if kind == "CE" else bar["high"]
        best = bar["high"] if kind == "CE" else bar["low"]
        if value(u, kind, k, short, exp, worst, vix, t) * (1 - O.SPREAD) <= stop:
            exit_px, why, t_exit = stop, "stop", t
            break
        best_v = value(u, kind, k, short, exp, best, vix, t) * (1 - O.SPREAD)
        if best_v >= target:
            exit_px, why, t_exit = target, "target", t
            break
        if idx_tgt is not None and sgn * (best - idx_tgt) >= 0:
            px = value(u, kind, k, short, exp, idx_tgt, vix, t) * (1 - O.SPREAD)
            if variant != "a":
                exit_px, why, t_exit = px, "index target", t
                break
            if half_px is None:
                half_px = px
                stop = max(stop, fill)              # rest: stop to entry
        if variant == "T" and best_v >= fill * 1.4:
            stop = max(stop, fill)
        elif variant in "UWXYZabcdefghi" and best_v >= fill * 1.4:
            stop = max(stop, fill * 1.2)
        elif variant == "V" and best_v >= fill * 1.3:
            stop = max(stop, best_v * 0.75)
        bucket = ts.floor("15min")
        if t >= (bucket + pd.Timedelta(minutes=15)).to_pydatetime() and bucket != last_bucket:
            last_bucket = bucket
            c = float(bar["close"])
            fb_buf = c * 0.001 if variant == "I" else 0.0   # I: must close 0.1% back inside
            back_in = (c < hi - fb_buf) if kind == "CE" else (c > lo + fb_buf)
            wrong_side = (c < lo) if kind == "CE" else (c > hi)
            inside = inside + 1 if back_in else 0
            if variant not in ("B", "L") and inside >= (3 if variant == "J" else 2):
                exit_px, why, t_exit = value(u, kind, k, short, exp, c, vix, t) * (1 - O.SPREAD), "failed breakout", t
                break
            if variant == "B" and wrong_side:
                exit_px, why, t_exit = value(u, kind, k, short, exp, c, vix, t) * (1 - O.SPREAD), "other side of range", t
                break
        if t.time() >= (time(15, 0) if variant == "M" else time(13, 30) if variant == "N" else O.OPT_TIME_EXIT):
            exit_px, why, t_exit = value(u, kind, k, short, exp, float(bar["close"]), vix, t) * (1 - O.SPREAD), "14:30 exit", t
            break
    if exit_px is None:
        last = after.iloc[-1]
        t_exit = after.index[-1].to_pydatetime()
        exit_px, why = value(u, kind, k, short, exp, float(last["close"]), vix, t_exit) * (1 - O.SPREAD), "close"
    if half_px is not None:
        exit_px, why = (half_px + exit_px) / 2, "half@MM + " + why   # 2-lot scale-out, shown per lot
    qty = lot
    buy_val, sell_val = qty * fill, qty * exit_px
    ch = legs * (O.charges(buy_val, "buy") + O.charges(sell_val, "sell"))
    net = sell_val - buy_val - ch
    return {"day": t0.date().isoformat(), "und": u, "kind": kind, "strike": k, "short": short, "entry_t": t0.strftime("%H:%M"),
            "fill": round(fill, 2), "exit": round(exit_px, 2), "why": why, "exit_t": t_exit.strftime("%H:%M"),
            "cost": round(buy_val), "net": round(net, 2)}


def main():
    bars, daily = load()
    print("BACKTEST_START")
    vixd = daily["VIX"]["close"]
    out = {v: [] for v in VARIANTS}
    for u in bars:
        df = bars[u]
        d = daily[u]["close"]
        for day in sorted(set(df.index.date)):
            if day >= datetime.now().date():
                continue  # today's session is not finished
            day_bars = df[df.index.date == day]
            prev = d[d.index.date < day]
            vx = vixd[vixd.index.date <= day]
            if prev.empty or vx.empty:
                continue
            for v in VARIANTS:
                pdd = daily[u][daily[u].index.date < day]
                tr = (pdd["high"] - pdd["low"]).iloc[-14:]
                ctx = {"atr": float(tr.mean()) if len(tr) else None, "ph": float(pdd["high"].iloc[-1]),
                       "pl": float(pdd["low"].iloc[-1]), "h5": float(pdd["high"].iloc[-5:].max()),
                       "l5": float(pdd["low"].iloc[-5:].min()), "ma20": float(pdd["close"].iloc[-20:].mean())}
                r = run_day(u, day_bars, float(prev.iloc[-1]), float(vx.iloc[-1]), v, ctx)
                if r and v == "F":
                    pd_ = daily[u][daily[u].index.date < day]
                    rb = day_bars[day_bars.index.time < time(9, 45)]
                    lo_, hi_ = float(rb["low"].min()), float(rb["high"].max())
                    vprev = vixd[vixd.index.date < day]
                    p1, p2 = pd_.iloc[-1], pd_.iloc[-2]
                    print(f"FEAT {r['day']} {u} {r['kind']} entry {r['entry_t']} range_pct {(hi_ - lo_) / lo_ * 100:.3f} "
                          f"gap {(float(day_bars['open'].iloc[0]) / float(prev.iloc[-1]) - 1) * 100:.3f} "
                          f"vix {float(vprev.iloc[-1]) if not vprev.empty else 0:.2f} "
                          f"prev_range_pct {(float(p1['high']) - float(p1['low'])) / float(p1['low']) * 100:.3f} "
                          f"prev_chg {(float(p1['close']) / float(p2['close']) - 1) * 100:.3f} "
                          f"ma20_dist {(float(p1['close']) / float(pd_['close'].iloc[-20:].mean()) - 1) * 100:.3f} "
                          + _sr_feats(day_bars, pd_, r) +
                          f" why {r['why'].replace(' ', '_')} net {r['net']:.0f}")
                if r and v == "U":   # trend study: distance of yesterday's close from several daily averages
                    pc = pdd["close"]
                    dist = " ".join(f"d{n} {(float(pc.iloc[-1]) / float(pc.iloc[-n:].mean()) - 1) * 100:.3f}" for n in (5, 10, 20, 50, 100))
                    e_t = datetime.combine(day, datetime.strptime(r["entry_t"], "%H:%M").time())
                    spot_e = float(day_bars["close"][day_bars.index < e_t].iloc[-1])
                    incl = (float(pc.iloc[-19:].sum()) + spot_e) / 20     # the average if today's price is counted as a 20th close
                    print(f"TF {r['day']} {r['kind']} net {r['net']:.0f} why {r['why'].replace(' ', '_')} {dist} "
                          f"prev {float(pc.iloc[-1]):.1f} ma20 {float(pc.iloc[-20:].mean()):.1f} ma20incl {incl:.1f} vix {float(vx.iloc[-1]):.2f}")
                if r:
                    out[v].append(r)
    for v in VARIANTS:
        trades = sorted(out[v], key=lambda r: r["day"])
        print(f"\n== variant {v} ==")
        eq, peak, dd = ACCOUNT, ACCOUNT, 0.0
        for r in trades:
            eq += r["net"]
            peak = max(peak, eq)
            dd = min(dd, eq - peak)
            print(f"{r['day']} {r['und']} {r['kind']} {r['strike']}{'/' + str(r['short']) if r['short'] else ''} "
                  f"in {r['entry_t']} @{r['fill']} out {r['exit_t']} @{r['exit']} {r['why']:<18} cost {r['cost']:>6} net {r['net']:+9.2f}")
        n = len(trades)
        if n:
            wins = [r for r in trades if r["net"] > 0]
            losses = [r for r in trades if r["net"] <= 0]
            print(f"SUMMARY {v}: trades {n}, win rate {len(wins) / n:.0%}, net Rs {sum(r['net'] for r in trades):+,.0f}, "
                  f"avg win Rs {sum(r['net'] for r in wins) / max(len(wins), 1):+,.0f}, "
                  f"avg loss Rs {sum(r['net'] for r in losses) / max(len(losses), 1):+,.0f}, "
                  f"worst Rs {min(r['net'] for r in trades):+,.0f} ({min(r['net'] for r in trades) / ACCOUNT:.1%} of 30k), "
                  f"max drawdown Rs {dd:,.0f}, avg cost Rs {sum(r['cost'] for r in trades) / n:,.0f}")
            ceq, cpeak, cdd, lots_max = ACCOUNT, ACCOUNT, 0.0, 1
            for r in trades:          # compounding: size each trade at SIZE_PCT of current equity
                lots = max(1, min(MAX_LOTS, int(ceq * SIZE_PCT // max(r["cost"], 1))))
                ceq += r["net"] * lots; cpeak = max(cpeak, ceq); cdd = min(cdd, (ceq - cpeak) / cpeak)
                lots_max = max(lots_max, lots)
                if ceq <= 0:
                    break
            print(f"COMPOUND {v}: start Rs {ACCOUNT:,.0f} -> Rs {ceq:,.0f} ({ceq / ACCOUNT - 1:+.0%}), "
                  f"worst drawdown {cdd:.0%}, up to {lots_max} lots, {trades[0]['day']}..{trades[-1]['day']}")
            for m in sorted({r["day"][:7] for r in trades}):
                mt = [r for r in trades if r["day"][:7] == m]
                print(f"  MONTH {v} {m}: trades {len(mt)}, net/lot Rs {sum(r['net'] for r in mt):+,.0f}")
            for u in bars:
                ut = [r for r in trades if r["und"] == u]
                if ut:
                    print(f"  {u}: trades {len(ut)}, win rate {sum(r['net'] > 0 for r in ut) / len(ut):.0%}, "
                          f"net Rs {sum(r['net'] for r in ut):+,.0f}, failed-breakout exits "
                          f"{sum(r['why'] == 'failed breakout' for r in ut)}")
        else:
            print(f"SUMMARY {v}: no trades")
    print("BACKTEST_END")


if __name__ == "__main__":
    main()
