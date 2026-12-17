"""Rule-based strategies. All three share one interface so the same code runs in
backtest, paper and live mode.

on_bar() is called after a bar has CLOSED, with history up to and including that bar.
Signals it returns are acted on at the NEXT bar's open (backtest/paper), or with a
marketable limit order / AMO (live). That avoids look-ahead bias.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time

import numpy as np
import pandas as pd

from .indicators import atr, rsi, sma


@dataclass
class Entry:
    symbol: str
    side: str            # "BUY" (long) or "SELL" (short, MIS only)
    stop: float
    target: float | None = None
    max_hold_bars: int | None = None
    ref_price: float = 0.0
    reason: str = ""


@dataclass
class Exit:
    symbol: str
    reason: str = ""


@dataclass
class MoveStop:
    """Raise (never lower) the protective stop of an open position. Applied by the engine
    straight after the bar closes, so it is in force from the next bar."""
    symbol: str
    stop: float
    reason: str = "trail"


@dataclass
class Position:
    symbol: str
    side: int            # +1 long, -1 short
    qty: int
    entry_price: float
    entry_time: pd.Timestamp
    stop: float
    target: float | None = None
    max_hold_bars: int | None = None
    bars_held: int = 0
    product: str = "CNC"
    entry_charges: float = 0.0
    meta: dict = field(default_factory=dict)


class Strategy:
    name = "base"
    timeframe = "day"       # "day" or "5minute"
    product = "CNC"
    symbols: list[str] = []
    warmup = 0

    def prepare(self, data: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        """Add causal indicator columns. Must not look ahead."""
        return data

    def on_bar(self, t: pd.Timestamp, hist: dict[str, pd.DataFrame],
               positions: dict[str, Position]) -> list[Entry | Exit]:
        raise NotImplementedError


class EtfMomentum(Strategy):
    """A. Monthly ETF rotation with a trend filter.

    On the first trading day of each month: rank ETFs by 6-month return; hold the top
    one if it is above its 200-day average, otherwise hold cash. Protective stop at
    3 x ATR(20). Low turnover keeps the flat Rs 15.34 DP charge from eating everything.
    """
    name = "etf_momentum"

    def __init__(self, symbols=("NIFTYBEES", "GOLDBEES", "JUNIORBEES"), lookback=126, trend=200, atr_mult=3.0):
        self.symbols = list(symbols)
        self.lookback, self.trend, self.atr_mult = lookback, trend, atr_mult
        self.warmup = max(lookback, trend) + 1

    def prepare(self, data):
        out = {}
        for s, df in data.items():
            df = df.copy()
            df["mom"] = df["close"] / df["close"].shift(self.lookback) - 1
            df["sma_trend"] = sma(df["close"], self.trend)
            df["atr"] = atr(df, 20)
            out[s] = df
        return out

    def on_bar(self, t, hist, positions):
        ref = hist[self.symbols[0]]
        if len(ref) < 2 or ref.index[-1] != t or ref.index[-1].month == ref.index[-2].month:
            return []  # only act on the first bar of a new month
        ranked = []
        for s in self.symbols:
            df = hist.get(s)
            if df is None or len(df) < self.warmup or df.index[-1] != t:
                continue
            row = df.iloc[-1]
            if np.isfinite(row["mom"]) and np.isfinite(row["sma_trend"]) and row["close"] > row["sma_trend"] and row["mom"] > 0:
                ranked.append((row["mom"], s, row))
        ranked.sort(reverse=True, key=lambda x: x[0])
        best = ranked[0][1] if ranked else None
        sigs: list = [Exit(s, "rebalance") for s in positions if s != best]
        if best and best not in positions:
            row = ranked[0][2]
            sigs.append(Entry(best, "BUY", stop=row["close"] - self.atr_mult * row["atr"],
                              ref_price=row["close"], reason=f"top momentum {ranked[0][0]:.1%}"))
        return sigs


class Rsi2MeanReversion(Strategy):
    """B. Buy short, sharp dips in an up-trending index ETF.

    Entry: close > 200-day SMA and RSI(2) < 10. Exit: close > 5-day SMA, or after 10
    bars, or protective stop 3% below the signal close.
    """
    name = "rsi2"

    def __init__(self, symbol="NIFTYBEES", entry_rsi=10.0, stop_pct=3.0, max_hold=10):
        self.symbols = [symbol]
        self.entry_rsi, self.stop_pct, self.max_hold = entry_rsi, stop_pct, max_hold
        self.warmup = 201

    def prepare(self, data):
        out = {}
        for s, df in data.items():
            df = df.copy()
            df["sma200"] = sma(df["close"], 200)
            df["sma5"] = sma(df["close"], 5)
            df["rsi2"] = rsi(df["close"], 2)
            out[s] = df
        return out

    def on_bar(self, t, hist, positions):
        s = self.symbols[0]
        df = hist[s]
        if len(df) < self.warmup or df.index[-1] != t:
            return []
        row = df.iloc[-1]
        if s in positions:
            return [Exit(s, "close > sma5")] if row["close"] > row["sma5"] else []
        if row["close"] > row["sma200"] and row["rsi2"] < self.entry_rsi:
            return [Entry(s, "BUY", stop=row["close"] * (1 - self.stop_pct / 100), max_hold_bars=self.max_hold,
                          ref_price=row["close"], reason=f"rsi2={row['rsi2']:.1f}")]
        return []


class OpeningRangeBreakout(Strategy):
    """C. Intraday (MIS) opening-range breakout on 5-minute bars.

    Range = first 15 minutes. Long on a close above the range high, short on a close
    below the range low, before 13:30. Stop = range midpoint, target = 2R, flat by 15:10.
    One trade per day. NEEDS live intraday data: the paid Kite Connect plan in practice.
    """
    name = "orb"
    timeframe = "5minute"
    product = "MIS"

    def __init__(self, symbol="SBIN", range_bars=3, last_entry=time(13, 30), flat_time=time(15, 10), rr=2.0,
                 allow_short=True):
        self.symbols = [symbol]
        self.range_bars, self.last_entry, self.flat_time, self.rr = range_bars, last_entry, flat_time, rr
        self.allow_short = allow_short
        self.warmup = range_bars + 1
        self._traded_day = None

    def prepare(self, data):
        out = {}
        for s, df in data.items():
            df = df.copy()
            day = df.index.normalize()
            n = df.groupby(day).cumcount()
            first = df[n < self.range_bars]
            orh = first.groupby(first.index.normalize())["high"].max()
            orl = first.groupby(first.index.normalize())["low"].min()
            df["or_high"] = np.where(n >= self.range_bars, day.map(orh), np.nan)
            df["or_low"] = np.where(n >= self.range_bars, day.map(orl), np.nan)
            out[s] = df
        return out

    def on_bar(self, t, hist, positions):
        s = self.symbols[0]
        df = hist[s]
        if df.index[-1] != t:
            return []
        row = df.iloc[-1]
        bar_end = (t + pd.Timedelta(minutes=5)).time()
        if s in positions:
            return [Exit(s, "time exit")] if bar_end >= self.flat_time else []
        if self._traded_day == t.date() or bar_end > self.last_entry or not np.isfinite(row["or_high"]):
            return []
        mid = (row["or_high"] + row["or_low"]) / 2
        c = row["close"]
        if c > row["or_high"]:
            self._traded_day = t.date()
            return [Entry(s, "BUY", stop=mid, target=c + self.rr * (c - mid), ref_price=c, reason="ORB long")]
        if self.allow_short and c < row["or_low"]:
            self._traded_day = t.date()
            return [Entry(s, "SELL", stop=mid, target=c - self.rr * (mid - c), ref_price=c, reason="ORB short")]
        return []


class StockMomentum(Strategy):
    """D. Weekly Nifty 100 momentum swing (long-only delivery). See the requirements doc.

    Once a week (first bar of each ISO week) rank stocks by 6-month return excluding the
    latest month. Buy top-ranked stocks that are above their 200-day average and within 10%
    of their 52-week high, until max_positions are held. No new entries when the market
    proxy (NIFTYBEES) is below its 200-day average. Initial stop 2 x ATR(20), trailed daily
    at highest close since entry minus 3 x ATR(20). Sell at the weekly review if a holding
    drops out of the top `exit_rank`, after a minimum hold.

    PAPER/BACKTEST ONLY for now: the trailing stop (MoveStop) is not wired to live GTTs yet.
    """
    name = "stock_momentum"
    paper_only = True
    tolerate_missing = True

    def __init__(self, symbols=None, market="NIFTYBEES", lookback=126, skip=21, trend=200, high_window=252,
                 near_high_pct=10.0, max_price=2500.0, min_adv_cr=50.0, max_positions=2, exit_rank=20,
                 min_hold=10, atr_n=20, stop_atr=2.0, trail_atr=3.0, membership=None, rebalance="weekly"):
        if rebalance not in ("weekly", "daily"):
            raise ValueError("rebalance must be 'weekly' or 'daily'")
        self.rebalance = rebalance
        if symbols is None:
            from .universe import load_universe
            symbols, _ = load_universe(None)
        self.stocks = [s for s in symbols if s != market]
        self.market = market
        self.symbols = self.stocks + [market]
        self.lookback, self.skip, self.trend, self.high_window = lookback, skip, trend, high_window
        self.near_high = near_high_pct / 100
        self.max_price, self.min_adv = max_price, min_adv_cr * 1e7
        self.max_positions, self.exit_rank, self.min_hold = max_positions, exit_rank, min_hold
        self.atr_n, self.stop_atr, self.trail_atr = atr_n, stop_atr, trail_atr
        self.membership = membership
        self.warmup = max(lookback + skip, trend, high_window) + 1
        self.last_ranking: list[tuple[str, float]] = []

    def prepare(self, data):
        out = {}
        for s, df in data.items():
            df = df.copy()
            df["sma_trend"] = sma(df["close"], self.trend)
            if s != self.market:
                df["mom"] = df["close"].shift(self.skip) / df["close"].shift(self.skip + self.lookback) - 1
                df["hi52"] = df["high"].rolling(self.high_window, min_periods=self.high_window).max()
                df["adv"] = sma(df["close"] * df["volume"], 20)
                df["atr"] = atr(df, self.atr_n)
            out[s] = df
        return out

    def _member(self, s, t) -> bool:
        if not self.membership:
            return True
        return any(a <= t <= b for a, b in self.membership.get(s, []))

    def on_bar(self, t, hist, positions):
        sigs: list = []
        # 1) daily: trail stops of open positions
        for s, p in positions.items():
            df = hist.get(s)
            if df is None or df.empty or df.index[-1] != t:
                continue
            since = df.loc[df.index >= p.entry_time, "close"]
            a = df["atr"].iloc[-1]
            if len(since) and np.isfinite(a):
                new = since.max() - self.trail_atr * a
                if new > p.stop:
                    sigs.append(MoveStop(s, float(new)))
        # 2) review: first bar of each week (weekly) or every bar (daily)
        mk = hist.get(self.market)
        if mk is None or len(mk) < 2 or mk.index[-1] != t:
            return sigs
        if self.rebalance == "weekly" and t.isocalendar()[:2] == mk.index[-2].isocalendar()[:2]:
            return sigs
        ranked = []
        for s in self.stocks:
            df = hist.get(s)
            if df is None or len(df) < self.warmup or df.index[-1] != t or not self._member(s, t):
                continue
            m = df["mom"].iloc[-1]
            if np.isfinite(m):
                ranked.append((float(m), s))
        ranked.sort(reverse=True)
        self.last_ranking = [(s, m) for m, s in ranked]
        top_exit = {s for _, s in ranked[: self.exit_rank]}
        exiting = set()
        for s, p in positions.items():
            if s not in top_exit and p.bars_held >= self.min_hold:
                sigs.append(Exit(s, "dropped out of top %d" % self.exit_rank))
                exiting.add(s)
        mrow = mk.iloc[-1]
        if not (np.isfinite(mrow["sma_trend"]) and mrow["close"] > mrow["sma_trend"]):
            return sigs                                   # market filter: no new entries
        slots = self.max_positions - (len(positions) - len(exiting))
        for m, s in ranked:
            if slots <= 0:
                break
            if s in positions or m <= 0:
                continue
            r = hist[s].iloc[-1]
            if not (r["close"] > r["sma_trend"] and r["close"] >= (1 - self.near_high) * r["hi52"]
                    and r["close"] <= self.max_price and r["adv"] >= self.min_adv and np.isfinite(r["atr"])):
                continue
            sigs.append(Entry(s, "BUY", stop=float(r["close"] - self.stop_atr * r["atr"]), ref_price=float(r["close"]),
                              reason=f"rank mom {m:.1%}"))
            slots -= 1
        return sigs


STRATEGIES = {"etf_momentum": EtfMomentum, "rsi2": Rsi2MeanReversion, "orb": OpeningRangeBreakout,
              "stock_momentum": StockMomentum}


def _register_claude():
    try:
        from .claude_picks import ClaudePicks
        STRATEGIES["claude_picks"] = ClaudePicks
    except ImportError:          # pydantic/anthropic not installed: the rule strategies still work
        pass


_register_claude()


def make_strategy(name: str, **kwargs) -> Strategy:
    try:
        return STRATEGIES[name](**kwargs)
    except KeyError:
        raise SystemExit(f"Unknown strategy {name!r}. Choose from: {', '.join(STRATEGIES)}")
