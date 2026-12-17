"""options_bot: high-risk Nifty / Bank Nifty option BUYING experiment. PAPER ONLY, never live.

A 1-week test (Nov 2026): start with Rs 11,000 of virtual money and aim for Rs 1,00,000.
Raised to Rs 30,000 on 2026-11-04.
Claude picks what to buy (call or put, strike, expiry, size, stop, target, time limit); the code
checks every decision and owns the exits.

With Kite Connect logged in for the day (kite_quotes.py), buys fill at the real ask, exits use the
option's real 5-minute candles and bid, and expiries come from the NFO instrument list.
Otherwise prices are ESTIMATES. Free data has no NSE option prices, so each option is priced with
Black-Scholes from the index level (Yahoo ^NSEI / ^NSEBANK, 5-minute bars) and India VIX as the
volatility, plus a 1% bid-ask spread on each side. Real premiums differ, above all near expiry
and on big moves, so treat results as a rough guide.

Contract facts used (check before any real use): Nifty lot 65, weekly expiry on Tuesday;
Bank Nifty lot 30, monthly expiry only (last Tuesday). If expiry falls on an NSE holiday it moves to the previous trading day.
Charges (Zerodha, options): Rs 20 per order, STT 0.1% of premium on sell, NSE 0.03503%,
SEBI 0.0001%, stamp 0.003% on buy, 18% GST on brokerage + exchange + SEBI fees.

Rules the code enforces:
  - buying options only (the most you can lose is the premium paid), no option selling
  - max 2 open positions; size may use all the cash (this is the high-risk experiment)
  - stop 15-70% of premium, target at least 1.5x the stop and at least 30%
  - no new buys after 14:45; any option is sold by 15:15 on its expiry day
  - stop and target are checked against every 5-minute bar since the last check
  - when cash cannot buy one lot, the experiment is over (busted); at Rs 1,00,000 it stops (target hit)
State lives in state/options.json.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from .kite_quotes import key as kq
from .sources import SOURCES, search_urls, search_errors

log = logging.getLogger(__name__)

NAME = "options_bot"
START_CAPITAL = 30000.0
TARGET = 100000.0
UNDERLYINGS = {
    "NIFTY": {"ticker": "^NSEI", "lot": 65, "step": 50, "weekly": True, "iv_mult": 1.0},
    "BANKNIFTY": {"ticker": "^NSEBANK", "lot": 30, "step": 100, "weekly": False, "iv_mult": 1.2},
}
VIX_TICKER = "^INDIAVIX"
RATE = 0.065
SPREAD = 0.01
OPEN, LAST_ENTRY, EXPIRY_EXIT, CLOSE = time(9, 15), time(14, 45), time(15, 15), time(15, 30)
MAX_POSITIONS = 2
MAX_TRADE_PCT = float(os.environ.get("OPTIONS_MAX_TRADE_PCT", "0.50"))   # most of equity one buy may cost
# Nifty only since Nov 12: the 60-day ORB backtest lost on Bank Nifty (-Rs 21k) and won on Nifty (+Rs 28k)
TRADE_UNDERLYINGS = {u.strip() for u in os.environ.get("OPTIONS_TRADE_UNDERLYINGS", "NIFTY").split(",") if u.strip()}
# quiet days: an opening range under 0.3% of the index (about 75 Nifty points) mostly gave failed breakouts
# (60-day backtest: those 12 trades lost Rs 6.9k; skipping them lifted the win rate from 42% to 50%)
MIN_RANGE_PCT = float(os.environ.get("OPTIONS_MIN_RANGE_PCT", "0.3"))
# 1-year backtest (Nov 2025-Nov 2026, Nifty): breakouts against the 20-day trend and on India VIX >= 16
# days lost most of the money. Trend filter alone: year -9.1k -> +28.2k per lot (drawdown -76k -> -28k), 2 months +54k -> +48k
TREND_FILTER = os.environ.get("OPTIONS_TREND_FILTER", "1") == "1"
MAX_VIX = float(os.environ.get("OPTIONS_MAX_VIX", "0"))   # 0 = off (trend filter only since 27 Nov)
GAP_PCT, GAP_WAIT = 0.8, time(10, 15)     # after an opening gap above 0.8%, no buys before 10:15
MAX_OTM = 4                                # far out-of-the-money strikes rarely pay (research 2026-11-05)
OPT_TIME_EXIT = time(14, 30)               # ORB studies exit at 14:30 if neither stop nor target hit
MIN_DAYS_LEFT = 2                          # don't buy an expiry 0-1 days away: theta is fastest there
BIG_MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
SMALL_MODEL = os.environ.get("CLAUDE_SMALL_MODEL") or "claude-haiku-5-5"
MAX_BIG_CALLS = int(os.environ.get("OPTIONS_MAX_BIG_CALLS", "10"))     # per day
BIG_GAP_HOLDING = timedelta(minutes=int(os.environ.get("OPTIONS_BIG_GAP_MIN", "45")))  # while holding, small reviews in between
MAX_SMALL_CALLS = int(os.environ.get("OPTIONS_MAX_SMALL_CALLS", "20"))  # per day


# ---------------- pricing ----------------
def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(spot: float, strike: float, years: float, vol: float, kind: str, r: float = RATE) -> float:
    if years <= 0 or vol <= 0:
        return max(0.0, spot - strike) if kind == "CE" else max(0.0, strike - spot)
    sd = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (r + vol * vol / 2) * years) / sd
    d2 = d1 - sd
    if kind == "CE":
        return spot * _ncdf(d1) - strike * math.exp(-r * years) * _ncdf(d2)
    return strike * math.exp(-r * years) * _ncdf(-d2) - spot * _ncdf(-d1)


def tick_round(x: float) -> float:
    return max(0.05, round(round(x / 0.05) * 0.05, 2))


# NSE trading holidays (2026 list). An expiry that lands on one moves to the previous trading day.
NSE_HOLIDAYS = {date.fromisoformat(d) for d in (
    "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03", "2026-04-14", "2026-05-01",
    "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20", "2026-11-10", "2026-11-24",
    "2026-12-25")}


def _trading_day_on_or_before(d: date) -> date:
    while d.weekday() >= 5 or d in NSE_HOLIDAYS:
        d -= timedelta(days=1)
    return d


def expiry_for(und: str, today: date, now_t: time | None = None) -> date:
    """Nifty: next Tuesday (today if Tuesday). Bank Nifty: last Tuesday of the month.
    Holidays move the expiry to the previous trading day."""
    def next_tue(d):
        while True:
            e = _trading_day_on_or_before(d + timedelta(days=(1 - d.weekday()) % 7))
            if e >= d:
                return e
            d = d + timedelta(days=(1 - d.weekday()) % 7 + 1)
    if UNDERLYINGS[und]["weekly"]:
        e = next_tue(today)
        if e == today and now_t and now_t >= EXPIRY_EXIT:
            e = next_tue(today + timedelta(days=1))
        return e
    y, m = today.year, today.month
    for _ in range(2):
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
        e = _trading_day_on_or_before(last - timedelta(days=(last.weekday() - 1) % 7))
        if e > today or (e == today and (now_t is None or now_t < EXPIRY_EXIT)):
            return e
        y, m = y + (m == 12), m % 12 + 1
    return e


def expiry_of(und: str, now: datetime, quotes=None) -> date:
    """Expiry to BUY: the nearest one at least MIN_DAYS_LEFT days away (real listed dates from Kite
    when connected, else the calendar rule)."""
    day = now.date()
    for _ in range(3):
        e = quotes.expiry(und, day, now.time() if day == now.date() else None) if quotes is not None else None
        e = e or expiry_for(und, day, now.time() if day == now.date() else None)
        if trading_days_between(now.date(), e) >= MIN_DAYS_LEFT:
            return e
        day = e + timedelta(days=1)
    return e


def trading_days_between(a: date, b: date) -> int:
    """NSE trading days after a, up to and including b (a Friday to the next Monday = 1)."""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += d.weekday() < 5 and d not in NSE_HOLIDAYS
    return n


def years_left(now: datetime, exp: date) -> float:
    mins = (datetime.combine(exp, CLOSE) - now).total_seconds() / 60
    return max(mins, 1) / (365 * 24 * 60)


def model_premium(und: str, kind: str, strike: float, exp: date, spot: float, vix: float, now: datetime) -> float:
    vol = max(vix, 8.0) / 100 * UNDERLYINGS[und]["iv_mult"]
    return bs_price(spot, strike, years_left(now, exp), vol, kind)


def atm(und: str, spot: float) -> float:
    step = UNDERLYINGS[und]["step"]
    return round(spot / step) * step


def strike_for(und: str, kind: str, spot: float, otm_steps: int) -> float:
    step = UNDERLYINGS[und]["step"]
    return atm(und, spot) + (otm_steps * step if kind == "CE" else -otm_steps * step)


def charges(premium_value: float, side: str) -> float:
    brokerage = 20.0
    exch = premium_value * 0.0003503
    sebi = premium_value * 0.000001
    stt = premium_value * 0.001 if side == "sell" else 0.0
    stamp = premium_value * 0.00003 if side == "buy" else 0.0
    return round(brokerage + exch + sebi + stt + stamp + 0.18 * (brokerage + exch + sebi), 2)


# ---------------- Claude's answer format ----------------
class OptBuy(BaseModel):
    underlying: Literal["NIFTY", "BANKNIFTY"]
    kind: Literal["CE", "PE"] = Field(description="CE if you expect the index to rise, PE if you expect it to fall")
    strikes_otm: int = Field(description="0 = at the money (preferred), 1..4 = that many strikes out of the money, -1..-2 = in the money")
    lots: int
    stop_pct: float = Field(description="sell if the premium falls this many % (15-70; default about 40)")
    target_pct: float = Field(description="sell if the premium rises this many % (at least 1.5x stop_pct; default about 80)")
    max_minutes: int = Field(description="time limit for the trade in minutes (the code also exits by 15:15 on expiry day)")
    invalidation: float = Field(0, description="index level that proves the idea wrong: for CE the code sells if a 15-minute "
                                "bar closes below it, for PE above it. 0 = none. Put the exit rule here, not in words")
    reason: str


class OptExit(BaseModel):
    id: str
    reason: str


class OptPlan(BaseModel):
    exits: list[OptExit] = Field(default_factory=list)
    buys: list[OptBuy] = Field(default_factory=list)
    view: str = ""


SYSTEM = """You run a high-risk, high-reward PAPER account, but you trade like a disciplined professional, not a gambler that buys Nifty and Bank Nifty options. \
The owner's goal is to grow the account toward Rs 1,00,000 quickly, so you may size big, but a \
smart desk still waits for a real edge: a trend day, a breakout from the opening range, a sharp \
reversal at a key level, a big news or global cue, or a volatility expansion. Buying options on a \
flat, choppy day bleeds premium to time decay; on those days the right answer is no trade. Do not chase an opening gap: after a gap above 1% the code blocks \
buys until 10:15; then buy only a pullback that holds a level, or a clean break after consolidation. One buy may cost at \
most 50% of the account, so pick strikes and lots that fit. Fewer, better trades beat many average ones. You can \
buy calls (CE) to bet on a rise or puts (PE) to bet on a fall. Nifty expires weekly on Tuesday, \
Bank Nifty monthly. Out-of-the-money strikes are cheap with big percentage moves but usually expire \
worthless; near expiry they decay very fast. Option prices given to you are real Kite quotes when \
option_prices says so, otherwise estimates from the index level and India VIX. Use web search for fresh, dated market news (global cues, FII flows, RBI, \
results of heavyweight stocks, SEBI or exchange rule changes) from sources such as """ + SOURCES + """. \
Prefer official sources and dated reports over opinion. For each buy, choose the strike, lots, a stop and target in % \
of premium, and a time limit. Exit positions only when the idea is clearly broken; give each buy an invalidation level so \
the code exits on a 15-minute close through it, and do not sell early on noise inside the range. Keep reasons to one or two \
sentences. Never invent prices."""


# ---------------- state ----------------
@dataclass
class State:
    cash: float = START_CAPITAL
    start_capital: float = START_CAPITAL
    positions: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    day: str = ""
    calls: dict = field(default_factory=lambda: {"big": 0, "small": 0})
    last_check: str = ""
    marks: dict = field(default_factory=dict)        # position id -> latest estimated premium
    status: str = ""                                 # "", "busted", "target hit"
    seq: int = 0
    last_big: str = ""                               # time of the last big (research) call today

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self.marks.get(i, p["entry"]) for i, p in self.positions.items())


def load_state(path: Path) -> State:
    if path.exists():
        return State(**json.loads(path.read_text()))
    return State()


def save_state(st: State, path: Path):
    path.write_text(json.dumps(asdict(st), indent=1, default=str))


# ---------------- market snapshot ----------------
def _sma20(d, now: datetime):
    """Average of the last 20 FINISHED daily closes (today's unfinished bar is left out, as in the backtest)."""
    if d is None:
        return None
    c = d["close"][[ix.date() < now.date() for ix in d.index]]
    return round(float(c.iloc[-20:].mean()), 1) if len(c) >= 20 else None


def snapshot(bars: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], vix: float, now: datetime,
             quotes=None) -> dict:
    out = {"vix": round(vix, 2), "option_prices": "estimates from index level and India VIX"}
    real_any = False
    for und in UNDERLYINGS:
        df = bars.get(und)
        if df is None or df.empty:
            continue
        today = df[df.index.date == now.date()]
        spot = float(df["close"].iloc[-1])
        d = daily.get(und)
        prev = float(d["close"].iloc[-2]) if d is not None and len(d) >= 2 and d.index[-1].date() == now.date() \
            else (float(d["close"].iloc[-1]) if d is not None and len(d) else spot)
        exp = expiry_of(und, now, quotes)
        k = atm(und, spot)
        prem = {}
        want = [(kind, n, strike_for(und, kind, spot, n)) for kind in ("CE", "PE") for n in (0, 2, 4, 6, 9, 12, 15)]
        real = quotes.prices([kq(und, exp, s, kind) for kind, n, s in want]) if quotes is not None else {}
        for kind, n, s in want:
            q = real.get(kq(und, exp, s, kind))
            if q:
                real_any = True
                prem[f"{kind} {int(s)} ({n} otm)"] = round(q["ask"], 2)
            else:
                prem[f"{kind} {int(s)} ({n} otm)"] = round(model_premium(und, kind, s, exp, spot, vix, now), 1)
        q = today["close"].resample("15min").last().dropna() if not today.empty else pd.Series(dtype=float)
        q = q[[ts + pd.Timedelta(minutes=15) <= pd.Timestamp(now) for ts in q.index]]   # finished candles only
        out[und] = {
            "spot": round(spot, 1), "prev_close": round(prev, 1), "change_pct": round((spot / prev - 1) * 100, 2),
            "open_gap_pct": round((float(today["open"].iloc[0]) / prev - 1) * 100, 2) if not today.empty else None,
            "day_high": round(float(today["high"].max()), 1) if not today.empty else None,
            "day_low": round(float(today["low"].min()), 1) if not today.empty else None,
            "opening_range_30m": [round(float(today["low"].iloc[:6].min()), 1), round(float(today["high"].iloc[:6].max()), 1)]
            if len(today) >= 6 else None,
            "last_15m_closes": [round(float(x), 1) for x in q.iloc[-10:]],   # finished 15-minute candles only
            "sma20_daily": _sma20(d, now),
            **_key_levels(d, now),
            "expiry": exp.isoformat(), "days_to_expiry": (exp - now.date()).days,
            "lot": UNDERLYINGS[und]["lot"], "atm_strike": int(k), "est_premiums": prem,
        }
    if real_any:
        out["option_prices"] = "real Kite quotes (ask price you would pay)"
    return out


# ---------------- trading ----------------
def _next_id(st: State) -> str:
    st.seq += 1
    return f"O{st.seq}"


def buy_price(und: str, kind: str, strike: float, exp: date, spot: float, vix: float, now: datetime, quotes=None) -> float:
    """Real ask from Kite when connected, else the estimate plus the spread."""
    if quotes is not None:
        q = quotes.prices([kq(und, exp, strike, kind)]).get(kq(und, exp, strike, kind))
        if q and q["ask"] > 0:
            return tick_round(q["ask"])
    return tick_round(model_premium(und, kind, strike, exp, spot, vix, now) * (1 + SPREAD))


def enforce(plan: OptPlan, st: State, snap: dict, now: datetime, quotes=None,
            equity: float | None = None) -> tuple[list, list, list]:
    """Returns (exits, buys, rejected). buys are (OptBuy, strike, expiry, qty, fill)."""
    exits = [x for x in plan.exits if x.id in st.positions]
    rejected, buys = [], []
    cash = st.cash
    slots = MAX_POSITIONS - len(st.positions) + len(exits)
    for b in plan.buys:
        tag = f"{b.underlying} {b.kind}"
        if now.time() >= LAST_ENTRY:
            rejected.append((tag, "no new buys after 14:45")); continue
        if b.underlying not in snap:
            rejected.append((tag, "no price data")); continue
        if slots <= 0:
            rejected.append((tag, f"max {MAX_POSITIONS} positions")); continue
        if b.underlying not in TRADE_UNDERLYINGS:
            rejected.append((tag, f"{b.underlying} options are off (backtest lost money); only {', '.join(sorted(TRADE_UNDERLYINGS))}")); continue
        if not (-2 <= b.strikes_otm <= MAX_OTM):
            rejected.append((tag, f"strike must be 2 in the money to {MAX_OTM} out of the money (far strikes rarely pay)")); continue
        if not (15 <= b.stop_pct <= 70):
            rejected.append((tag, "stop must be 15-70% of premium")); continue
        if b.target_pct < max(30, 1.5 * b.stop_pct):
            rejected.append((tag, "target must be at least 30% and 1.5x the stop")); continue
        spot = snap[b.underlying]["spot"]
        if b.invalidation and ((b.kind == "CE" and b.invalidation >= spot) or (b.kind == "PE" and b.invalidation <= spot)):
            b.invalidation = 0.0          # wrong side of the market: would exit at once, so ignore it
        exp = expiry_of(b.underlying, now, quotes)
        strike = strike_for(b.underlying, b.kind, spot, b.strikes_otm)
        fill = buy_price(b.underlying, b.kind, strike, exp, spot, snap["vix"], now, quotes)
        lot = UNDERLYINGS[b.underlying]["lot"]
        per_lot = fill * lot
        rng = breakout_range(snap[b.underlying], b.kind, now)
        closes = snap[b.underlying].get("last_15m_closes") or []
        if rng and not (closes and ((b.kind == "CE" and closes[-1] > rng[1]) or (b.kind == "PE" and closes[-1] < rng[0]))):
            rejected.append((tag, f"breakout not confirmed: wait for a finished 15-minute close "
                                  f"{'above' if b.kind == 'CE' else 'below'} the {rng[0]:.0f}-{rng[1]:.0f} opening range")); continue
        if rng and (rng[1] - rng[0]) / rng[0] * 100 < MIN_RANGE_PCT:
            rejected.append((tag, f"quiet day: the {rng[1] - rng[0]:.0f}-point opening range is under {MIN_RANGE_PCT}% of the index, "
                                  "breakouts from ranges this small mostly failed in the backtest")); continue
        sma, prev = snap[b.underlying].get("sma20_daily"), snap[b.underlying].get("prev_close")
        if rng and TREND_FILTER and sma and prev and (prev > sma) != (b.kind == "CE"):
            rejected.append((tag, f"against the trend: yesterday's close {prev:,.0f} is {'below' if prev < sma else 'above'} the "
                                  f"20-day average {sma:,.0f}, and breakouts against the trend lost money over the past year")); continue
        if rng and MAX_VIX and snap.get("vix", 0) >= MAX_VIX:
            rejected.append((tag, f"India VIX {snap['vix']:.1f} is {MAX_VIX:.0f} or more: range breakouts lost money on such days "
                                  "over the past year")); continue
        gap = snap[b.underlying].get("open_gap_pct")
        if gap is not None and abs(gap) > GAP_PCT and now.time() < GAP_WAIT:
            rejected.append((tag, f"opening gap {gap:+.1f}%: no buys before {GAP_WAIT:%H:%M}, wait for a pullback that holds")); continue
        if gap is not None and abs(gap) > GAP_PCT and rng and b.kind != ("CE" if gap > 0 else "PE"):
            rejected.append((tag, f"opening gap {gap:+.1f}%: a range breakout is only taken in the gap's direction")); continue
        budget = min(cash, MAX_TRADE_PCT * (st.equity() if equity is None else equity))
        afford = int((budget - 25) // (per_lot * 1.002)) if per_lot > 0 else 0
        lots = min(max(b.lots, 1), afford)
        if lots < 1:
            rejected.append((tag, f"one lot costs about Rs {per_lot:,.0f}, more than {MAX_TRADE_PCT:.0%} of the account "
                                  f"(Rs {budget:,.0f})")); continue
        cost = lots * per_lot + charges(lots * per_lot, "buy")
        cash -= cost
        slots -= 1
        buys.append((b, strike, exp, lots * lot, fill))
    return exits, buys, rejected


def open_pos(st: State, b: OptBuy, strike: float, exp: date, qty: int, fill: float, now: datetime) -> dict:
    value = qty * fill
    ch = charges(value, "buy")
    st.cash = round(st.cash - value - ch, 2)
    i = _next_id(st)
    deadline = min(now + timedelta(minutes=max(5, b.max_minutes)), datetime.combine(exp, EXPIRY_EXIT),
                   datetime.combine(now.date(), OPT_TIME_EXIT) if now.time() < OPT_TIME_EXIT else datetime.combine(exp, EXPIRY_EXIT))
    p = {"id": i, "underlying": b.underlying, "kind": b.kind, "strike": strike, "expiry": exp.isoformat(),
         "qty": qty, "lots": qty // UNDERLYINGS[b.underlying]["lot"], "entry": fill, "entry_charges": ch,
         "stop": tick_round(fill * (1 - b.stop_pct / 100)), "target": tick_round(fill * (1 + b.target_pct / 100)),
         "opened": now.isoformat(timespec="minutes"), "deadline": deadline.isoformat(timespec="minutes"),
         "reason": b.reason, "invalidation": float(b.invalidation or 0)}
    st.positions[i] = p
    st.marks[i] = fill
    return p


def close_pos(st: State, i: str, price: float, now: datetime, reason: str) -> dict:
    p = st.positions.pop(i)
    st.marks.pop(i, None)
    value = p["qty"] * price
    ch = charges(value, "sell")
    st.cash = round(st.cash + value - ch, 2)
    net = round(value - p["qty"] * p["entry"] - p["entry_charges"] - ch, 2)
    t = {**p, "exit": price, "closed": now.isoformat(timespec="minutes"), "exit_reason": reason, "net": net,
         "return_pct": round((price / p["entry"] - 1) * 100, 1)}
    st.trades.append(t)
    return t


def name(p: dict) -> str:
    return f"{p['underlying']} {int(p['strike'])} {p['kind']} {p['expiry'][5:]}"


def manage_exits(st: State, bars: dict[str, pd.DataFrame], vix: float, now: datetime, quotes=None) -> list[dict]:
    """Walk each 5-minute bar since the last check; stop is checked before target (cautious).
    With Kite connected, the option's own candles and bid price are used instead of estimates."""
    closed = []
    since = datetime.fromisoformat(st.last_check) if st.last_check else None
    for i, p in list(st.positions.items()):
        df = bars.get(p["underlying"])
        if df is None or df.empty:
            continue
        exp = date.fromisoformat(p["expiry"])
        opened = datetime.fromisoformat(p["opened"])
        start = max(opened, since) if since else opened
        if quotes is not None and (r := _real_exit(st, i, p, quotes, exp, start, now)) is not None:
            if r != "held":
                closed.append(r)
            continue
        seg = df[(df.index > pd.Timestamp(start)) & (df.index <= pd.Timestamp(now))]
        done = False
        for ts, bar in seg.iterrows():
            t = ts.to_pydatetime().replace(tzinfo=None) + timedelta(minutes=5)     # bar end
            t = min(t, now)
            worst_spot = bar["low"] if p["kind"] == "CE" else bar["high"]
            best_spot = bar["high"] if p["kind"] == "CE" else bar["low"]
            worst = model_premium(p["underlying"], p["kind"], p["strike"], exp, worst_spot, vix, t) * (1 - SPREAD)
            best = model_premium(p["underlying"], p["kind"], p["strike"], exp, best_spot, vix, t) * (1 - SPREAD)
            if worst <= p["stop"]:
                closed.append(close_pos(st, i, p["stop"], t, "stop")); done = True; break
            if best >= p["target"]:
                closed.append(close_pos(st, i, p["target"], t, "target")); done = True; break
            lock_profit(p, best)
        if done:
            continue
        spot = float(df["close"].iloc[-1])
        mark = tick_round(model_premium(p["underlying"], p["kind"], p["strike"], exp, spot, vix, now) * (1 - SPREAD))
        st.marks[i] = mark
        if now >= datetime.fromisoformat(p["deadline"]):
            why = "expiry-day 15:15 exit" if now.date() == exp and now.time() >= EXPIRY_EXIT else "time limit"
            closed.append(close_pos(st, i, mark, now, why))
    for i, p in list(st.positions.items()):
        if _invalidated(p, bars.get(p["underlying"]), start_of(st, p), now):
            closed.append(close_pos(st, i, st.marks.get(i, p["entry"]), now,
                                    f"idea invalidated: 15-min close {'below' if p['kind'] == 'CE' else 'above'} {p['invalidation']:.0f}"))
        elif _failed_breakout(p, bars.get(p["underlying"]), now):
            lo, hi = p["or_range"]
            closed.append(close_pos(st, i, st.marks.get(i, p["entry"]), now,
                                    f"failed breakout: {FAILED_BREAKOUT_BARS} 15-min closes back inside the {lo:.0f}-{hi:.0f} opening range"))
    return closed


FAILED_BREAKOUT_BARS = 2


def _key_levels(d, now: datetime) -> dict:
    """Support/resistance from earlier sessions: yesterday's and the 5-day high/low."""
    if d is None or not len(d):
        return {}
    past = d[[ix.date() < now.date() for ix in d.index]]
    if past.empty:
        return {}
    return {"prev_day_high": round(float(past["high"].iloc[-1]), 1), "prev_day_low": round(float(past["low"].iloc[-1]), 1),
            "high_5d": round(float(past["high"].iloc[-5:].max()), 1), "low_5d": round(float(past["low"].iloc[-5:].min()), 1)}


def breakout_range(snap_u: dict, kind: str, now: datetime) -> list | None:
    """The 9:15-9:45 range when this buy is a breakout from it (CE above the high, PE below the low)."""
    rng = snap_u.get("opening_range_30m")
    if not rng or now.time() < time(9, 45):
        return None
    lo, hi = rng
    spot = snap_u["spot"]
    return [lo, hi] if (kind == "CE" and spot > hi) or (kind == "PE" and spot < lo) else None


def _failed_breakout(p: dict, df, now: datetime) -> bool:
    """ORB trades: the last FAILED_BREAKOUT_BARS completed 15-minute closes since entry are back inside the range."""
    rng = p.get("or_range")
    if not rng or df is None or df.empty:
        return False
    opened = pd.Timestamp(datetime.fromisoformat(p["opened"]))
    seg = df[(df.index >= opened - pd.Timedelta(minutes=15)) & (df.index <= pd.Timestamp(now))]
    q = seg["close"].resample("15min").last().dropna()
    q = q[[ts + pd.Timedelta(minutes=15) <= pd.Timestamp(now) and ts + pd.Timedelta(minutes=15) > opened
           for ts in q.index]]
    if len(q) < FAILED_BREAKOUT_BARS:
        return False
    last = q.iloc[-FAILED_BREAKOUT_BARS:]
    return bool((last < rng[1]).all() if p["kind"] == "CE" else (last > rng[0]).all())


LOCK_AT = float(os.environ.get("OPTIONS_LOCK_AT", "0.40"))   # once the premium has been this far up...
LOCK_TO = float(os.environ.get("OPTIONS_LOCK_TO", "0.20"))   # ...raise the stop to lock this much profit


def lock_profit(p: dict, high: float) -> None:
    """Profit lock: after the premium has reached entry x (1 + LOCK_AT), the stop never sits below entry x (1 + LOCK_TO)."""
    if LOCK_AT > 0 and high >= p["entry"] * (1 + LOCK_AT):
        p["stop"] = max(p["stop"], tick_round(p["entry"] * (1 + LOCK_TO)))


def _new_high(p: dict, q: dict) -> float | None:
    """Option's traded high reached since the last check, from the quote's day high (None if no new high).
    The first sighting only records the level, so a high made before the entry is never counted."""
    dh = q.get("high")
    if not dh:
        return None
    prev = p.get("opt_high_seen")
    p["opt_high_seen"] = max(float(dh), float(prev or 0))
    return float(dh) if prev is not None and float(dh) > float(prev) else None


def watch_stops(st: State, quotes, now: datetime) -> list[dict]:
    """Between 15-minute ticks: check each option's live bid against its stop and target only."""
    closed = []
    for i, p in list(st.positions.items()):
        k = kq(p["underlying"], date.fromisoformat(p["expiry"]), p["strike"], p["kind"])
        q = quotes.prices([k]).get(k)
        if not q or not q.get("bid"):
            continue
        mark = tick_round(q["bid"])
        st.marks[i] = mark
        hi = _new_high(p, q)
        if mark <= p["stop"]:
            closed.append(close_pos(st, i, mark, now, "stop (5-min watch)"))
        elif hi is not None and hi >= p["target"]:     # traded through the target between checks: a resting order fills
            closed.append(close_pos(st, i, p["target"], now, "target (traded high, 5-min watch)"))
        elif mark >= p["target"]:
            closed.append(close_pos(st, i, mark, now, "target (5-min watch)"))
        else:
            lock_profit(p, max(mark, hi or 0))
    return closed


def start_of(st: State, p: dict) -> datetime:
    opened = datetime.fromisoformat(p["opened"])
    return max(opened, datetime.fromisoformat(st.last_check)) if st.last_check else opened


def _invalidated(p: dict, df, start: datetime, now: datetime) -> bool:
    lvl = float(p.get("invalidation") or 0)
    if not lvl or df is None or df.empty:
        return False
    seg = df[(df.index >= pd.Timestamp(start) - pd.Timedelta(minutes=15)) & (df.index <= pd.Timestamp(now))]
    q = seg["close"].resample("15min").last().dropna()
    q = q[[ts + pd.Timedelta(minutes=15) <= pd.Timestamp(now) and ts + pd.Timedelta(minutes=15) > pd.Timestamp(start)
           for ts in q.index]]                    # completed 15-minute bars that ended since the last check
    return bool(((q < lvl) if p["kind"] == "CE" else (q > lvl)).any())


def _real_exit(st: State, i: str, p: dict, quotes, exp: date, start: datetime, now: datetime):
    """Exit check on real prices. Returns a closed trade, "held", or None (no real data: use estimates)."""
    k = kq(p["underlying"], exp, p["strike"], p["kind"])
    q = quotes.prices([k]).get(k)
    if not q:
        return None
    candles = quotes.option_bars(k, start.replace(second=0, microsecond=0), now)
    hi = _new_high(p, q)
    if candles is None and hi is not None:          # no candles: fall back to the quote's day high since the last check
        if hi >= p["target"]:
            return close_pos(st, i, p["target"], now, "target (traded high)")
        lock_profit(p, hi)
    if candles is not None:
        for ts, bar in candles[(candles.index >= pd.Timestamp(start) - pd.Timedelta(minutes=5)) &
                               (candles.index <= pd.Timestamp(now))].iterrows():
            t = min(ts.to_pydatetime() + timedelta(minutes=5), now)
            if t <= start:
                continue
            if bar["low"] <= p["stop"]:
                return close_pos(st, i, tick_round(min(p["stop"], float(bar["open"]))), t, "stop")  # gap below stop fills at the open
            if bar["high"] >= p["target"]:
                return close_pos(st, i, p["target"], t, "target")
            lock_profit(p, float(bar["high"]))
    mark = tick_round(q["bid"])
    if mark <= p["stop"]:
        return close_pos(st, i, mark, now, "stop")
    if mark >= p["target"]:
        return close_pos(st, i, mark, now, "target")
    st.marks[i] = mark
    lock_profit(p, mark)
    if now >= datetime.fromisoformat(p["deadline"]):
        why = "expiry-day 15:15 exit" if now.date() == exp and now.time() >= EXPIRY_EXIT else "time limit"
        return close_pos(st, i, mark, now, why)
    return "held"


def ask(client, model: str, prompt: str, search: bool) -> tuple[OptPlan, dict]:
    usage = {"model": model, "input": 0, "output": 0, "sources": [], "search_errors": []}
    kw = dict(model=model, max_tokens=8000, system=SYSTEM)
    notes = ""
    if search:
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": int(os.environ.get("SEARCH_MAX_USES", "10"))}]
        msgs = [{"role": "user", "content": prompt}]
        r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
        for _ in range(4):
            usage["input"] += r.usage.input_tokens; usage["output"] += r.usage.output_tokens
            usage["sources"] += [u for u in search_urls(r) if u not in usage["sources"]]
            usage["search_errors"] += search_errors(r)
            if r.stop_reason != "pause_turn":
                break
            msgs = msgs + [{"role": "assistant", "content": r.content}]
            r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
        notes = "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    content = prompt + (f"\n\nYour research:\n{notes}\n\nNow give the final decisions." if notes else "")
    parsed = client.messages.parse(output_format=OptPlan, messages=[{"role": "user", "content": content}], **kw)
    u = getattr(parsed, "usage", None)
    if u is not None:
        usage["input"] += u.input_tokens; usage["output"] += u.output_tokens
    if parsed.parsed_output is None:
        raise RuntimeError("no usable plan")
    return parsed.parsed_output, usage


def tick(st: State, bars: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], vix: float, now: datetime,
         client=None, quotes=None) -> dict:
    rep = {"time": now.isoformat(timespec="minutes"), "closed": [], "opened": [], "rejected": [], "view": "", "asked": None}
    if now.weekday() >= 5 or not (OPEN <= now.time() <= CLOSE):
        rep["skipped"] = "market closed"
        return rep
    today = now.date().isoformat()
    if st.day != today:
        st.day, st.calls = today, {"big": 0, "small": 0}
    rep["closed"] = manage_exits(st, bars, vix, now, quotes)
    st.last_check = now.isoformat(timespec="minutes")
    snap = snapshot(bars, daily, vix, now, quotes)
    rep["prices"] = "kite" if snap["option_prices"].startswith("real") else "estimate"
    for u in UNDERLYINGS:
        if u in snap:
            snap[u]["max_affordable_premium"] = round(max(min(st.cash, MAX_TRADE_PCT * st.equity()) - 25, 0) / 1.012
                                                      / UNDERLYINGS[u]["lot"], 1)
    rep["snapshot"] = snap
    eq = st.equity()
    if not st.status and eq >= TARGET:
        st.status = "target hit"
    cheapest = min((UNDERLYINGS[u]["lot"] * tick_round(min(v for v in snap[u]["est_premiums"].values()) * (1 + SPREAD))
                    for u in UNDERLYINGS if u in snap), default=0)
    if not st.status and not st.positions and cheapest and st.cash - 25 < cheapest:
        st.status = "busted"
    if st.status:
        rep["skipped"] = f"experiment over: {st.status}"
        if not st.positions:
            return rep
    held = [{"id": i, "option": name(p), "qty": p["qty"], "entry": p["entry"], "now": st.marks.get(i),
             "stop": p["stop"], "target": p["target"], "invalidation": p.get("invalidation", 0),
             "opened": p["opened"], "deadline": p["deadline"],
             "reason": p["reason"]} for i, p in st.positions.items()]
    entries_ok = not st.status and now.time() < LAST_ENTRY and len(st.positions) < MAX_POSITIONS
    recent_big = bool(st.last_big) and st.last_big[:10] == today and \
        now - datetime.fromisoformat(st.last_big) < BIG_GAP_HOLDING
    if entries_ok and st.calls["big"] < MAX_BIG_CALLS and not (held and recent_big):
        model, search, kind = BIG_MODEL, True, "big"
    elif held and st.calls["small"] < MAX_SMALL_CALLS:
        model, search, kind = SMALL_MODEL, False, "small"
    else:
        return rep
    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            rep["skipped"] = "no ANTHROPIC_API_KEY"
            return rep
        import anthropic
        client = anthropic.Anthropic()
    recent = [{"option": name(t), "net": t["net"], "return_pct": t["return_pct"], "why": t["exit_reason"]}
              for t in st.trades[-8:]]
    prompt = (f"Time: {now:%a %Y-%m-%d %H:%M} IST. New buys allowed until {LAST_ENTRY:%H:%M}.\n"
              f"Account: equity Rs {eq:,.0f}, cash Rs {st.cash:,.0f}, goal Rs {TARGET:,.0f}. "
              f"Free slots {MAX_POSITIONS - len(st.positions)}. Claude calls left today: "
              f"{MAX_BIG_CALLS - st.calls['big']} for new trades.\n"
              f"Market (option premiums per unit, multiply by lot size; option_prices says if they are real or estimated):\n{json.dumps(snap)}\n"
              f"Holdings: {json.dumps(held) if held else 'none'}\n"
              f"Recent closed trades: {json.dumps(recent) if recent else 'none'}\n"
              + ("" if kind == "big" else "Review the holdings only; do not propose buys."))
    if kind == "big":
        from .feeds import digest
        if (d := digest()):
            prompt += "\n\n" + d
    st.calls[kind] += 1
    if kind == "big":
        st.last_big = now.isoformat(timespec="minutes")
    try:
        plan, usage = ask(client, model, prompt, search)
    except Exception as e:
        log.error("options_bot: Claude call failed: %s", e)
        rep["skipped"] = f"Claude call failed ({type(e).__name__}); no changes"
        return rep
    if kind == "small":
        plan.buys = []
        if plan.exits:      # the cheap reviewer may not sell early; exits come from stop/target/invalidation/time or a research call
            rep["rejected"] += [(x.id, f"small review wanted to sell ({x.reason[:80]}); kept, rules decide") for x in plan.exits]
            plan.exits = []
    rep["asked"], rep["view"] = usage, plan.view
    exits, buys, rejected = enforce(plan, st, snap, now, quotes)
    for x in exits:
        rep["closed"].append(close_pos(st, x.id, st.marks.get(x.id, st.positions[x.id]["entry"]), now, f"claude: {x.reason}"))
    for b, strike, exp, qty, fill in buys:
        p = open_pos(st, b, strike, exp, qty, fill, now)
        p["sources"] = usage.get("sources", [])[:8]
        rep["opened"].append(p)
    rep["rejected"] += rejected
    return rep
