"""Bar-by-bar simulator used by BOTH the backtester and paper mode, so paper results
are produced by exactly the same fill, charge and risk logic as the backtest.

Fill rules (deliberately pessimistic):
- signals from bar t fill at bar t+1's open, plus slippage against you
- a stop that is gapped through fills at the open, not the stop price
- if a bar touches both stop and target, the stop is assumed to fill first
- MIS positions are squared off at the last bar of each day
- daily-loss / drawdown breaches flatten everything at that bar's close
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import pandas as pd

from .charges import Charges, leg_charges
from .risk import RiskManager
from .strategies import Entry, Exit, MoveStop, Position, Strategy

log = logging.getLogger(__name__)


@dataclass
class Trade:
    symbol: str
    side: int
    qty: int
    entry_time: pd.Timestamp
    entry_price: float
    exit_time: pd.Timestamp
    exit_price: float
    gross: float
    charges: float
    net: float
    reason: str


class SimEngine:
    def __init__(self, strategy: Strategy, risk: RiskManager, slippage_pct: float = 0.05,
                 monthly_fixed_cost: float = 0.0, etf_tax_rates: bool = False):
        self.strategy, self.risk = strategy, risk
        self.slip = slippage_pct / 100
        self.monthly_fixed_cost = monthly_fixed_cost
        self.etf_tax_rates = etf_tax_rates
        self.cash = risk.cfg.starting_capital
        self.positions: dict[str, Position] = {}
        self.pending: list[Entry | Exit] = []
        self.trades: list[Trade] = []
        self.events: list[tuple] = []           # (time, kind, text) for paper-mode logging
        self.equity_curve: list[tuple[pd.Timestamp, float]] = []
        self.last_close: dict[str, float] = {}
        self.total_charges = Charges()
        self.fixed_costs_paid = 0.0
        self.last_t: pd.Timestamp | None = None
        self._month = None
        self.stopped = False

    # ---------- helpers ----------
    def equity(self) -> float:
        return self.cash + sum(p.side * p.qty * self.last_close.get(s, p.entry_price) for s, p in self.positions.items())

    def _charge(self, value, side, product, symbol) -> float:
        c = leg_charges(value, side, product, symbol, self.etf_tax_rates)
        self.total_charges = self.total_charges + c
        return c.total

    def _open(self, t, e: Entry, price: float, qty: int):
        side = 1 if e.side == "BUY" else -1
        product = self.strategy.product
        ch = self._charge(qty * price, e.side, product, e.symbol)
        self.cash -= side * qty * price + ch
        self.positions[e.symbol] = Position(e.symbol, side, qty, price, t, e.stop, e.target, e.max_hold_bars,
                                            0, product, ch)
        self.risk.on_order()
        self.events.append((t, "ENTRY", f"{e.side} {qty} {e.symbol} @ {price:.2f} stop {e.stop:.2f} ({e.reason})"))

    def _close(self, t, p: Position, price: float, reason: str):
        side_str = "SELL" if p.side == 1 else "BUY"
        ch = self._charge(p.qty * price, side_str, p.product, p.symbol)
        self.cash += p.side * p.qty * price - ch
        gross = p.side * p.qty * (price - p.entry_price)
        tr = Trade(p.symbol, p.side, p.qty, p.entry_time, p.entry_price, t, price, gross, p.entry_charges + ch,
                   gross - p.entry_charges - ch, reason)
        self.trades.append(tr)
        del self.positions[p.symbol]
        self.risk.on_order()
        self.events.append((t, "EXIT", f"{p.symbol} @ {price:.2f} net Rs {tr.net:.2f} ({reason})"))
        return tr

    def _adverse(self, price, side_sign, entering: bool) -> float:
        # buying (long entry / short exit) pays up; selling receives less
        buying = (side_sign == 1) == entering
        return price * (1 + self.slip) if buying else price * (1 - self.slip)

    def flatten(self, t, reason: str):
        for p in list(self.positions.values()):
            px = self.last_close.get(p.symbol, p.entry_price)
            self._close(t, p, self._adverse(px, p.side, False), reason)
        self.pending = []

    # ---------- the main step ----------
    def step(self, t: pd.Timestamp, bars: dict[str, pd.Series], hist: dict[str, pd.DataFrame],
             last_bar_of_day: dict[str, bool] | None = None) -> list[Entry | Exit]:
        if self.stopped:
            return []
        last_bar_of_day = last_bar_of_day or {}
        # new day / new month bookkeeping
        self.risk.on_new_day(t.date(), self.equity())
        ym = (t.year, t.month)
        if self._month is not None and ym != self._month and self.monthly_fixed_cost:
            self.cash -= self.monthly_fixed_cost
            self.fixed_costs_paid += self.monthly_fixed_cost
        self._month = ym

        # 1) fill pending signals at this bar's open
        pending, self.pending = self.pending, []
        for sig in sorted(pending, key=lambda s: isinstance(s, Entry)):   # exits first
            bar = bars.get(sig.symbol)
            if bar is None:
                self.pending.append(sig)       # symbol had no bar now; try next bar
                continue
            if isinstance(sig, Exit):
                p = self.positions.get(sig.symbol)
                if p:
                    self._close(t, p, self._adverse(bar["open"], p.side, False), sig.reason)
                continue
            if sig.symbol in self.positions:
                continue
            side = 1 if sig.side == "BUY" else -1
            px = self._adverse(bar["open"], side, True)
            if (side == 1 and px <= sig.stop) or (side == -1 and px >= sig.stop):
                self.events.append((t, "SKIP", f"{sig.symbol} opened beyond stop"))
                continue
            bp = self.cash if self.strategy.product == "CNC" else self.equity() * self.risk.cfg.max_position_value_pct / 100
            qty, why = self.risk.size_entry(sig.symbol, px, sig.stop, self.equity(), bp, len(self.positions),
                                            self.strategy.product)
            if qty <= 0:
                self.events.append((t, "BLOCKED", f"{sig.symbol}: {why}"))
                continue
            self._open(t, sig, px, qty)

        # 2) stops / targets / max-hold within this bar
        for s, p in list(self.positions.items()):
            bar = bars.get(s)
            if bar is None:
                continue
            o, h, l = bar["open"], bar["high"], bar["low"]
            if p.side == 1:
                if o <= p.stop:
                    self._close(t, p, o * (1 - self.slip), "stop (gap)")
                elif l <= p.stop:
                    self._close(t, p, p.stop * (1 - self.slip), "stop")
                elif p.target and h >= p.target:
                    self._close(t, p, max(p.target, o), "target")
            else:
                if o >= p.stop:
                    self._close(t, p, o * (1 + self.slip), "stop (gap)")
                elif h >= p.stop:
                    self._close(t, p, p.stop * (1 + self.slip), "stop")
                elif p.target and l <= p.target:
                    self._close(t, p, min(p.target, o), "target")

        # 3) mark to market
        for s, bar in bars.items():
            self.last_close[s] = float(bar["close"])
        for s, p in list(self.positions.items()):
            if s in bars:
                p.bars_held += 1
                if p.max_hold_bars and p.bars_held >= p.max_hold_bars:
                    self.pending.append(Exit(s, "max hold"))
                if p.product == "MIS" and last_bar_of_day.get(s):
                    self._close(t, p, self._adverse(bars[s]["close"], p.side, False), "MIS square-off")

        # 4) risk limits on marked equity
        breach = self.risk.update_equity(self.equity())
        if breach:
            self.flatten(t, f"risk: {breach}")
            if breach == "drawdown":
                self.stopped = True
        self.equity_curve.append((t, self.equity()))
        self.last_t = t
        if breach:
            return []

        # 5) strategy decides on the closed bar
        sigs = self.strategy.on_bar(t, hist, dict(self.positions)) if not self.risk.blocked_reason() else []
        # stop moves apply now (raise only), so they are in force from the next bar
        for sg in [x for x in sigs if isinstance(x, MoveStop)]:
            p = self.positions.get(sg.symbol)
            if p and ((p.side == 1 and sg.stop > p.stop) or (p.side == -1 and sg.stop < p.stop)):
                self.events.append((t, "STOP", f"{sg.symbol} stop {p.stop:.2f} -> {sg.stop:.2f} ({sg.reason})"))
                p.stop = sg.stop
        sigs = [x for x in sigs if not isinstance(x, MoveStop)]
        # drop duplicate exits already queued
        queued = {(type(x), x.symbol) for x in self.pending}
        for sg in sigs:
            if (type(sg), sg.symbol) not in queued:
                self.pending.append(sg)
        return sigs
