"""Hard risk controls shared by backtest, paper and live mode.

- max loss per trade (stop distance x qty + estimated charges <= X% of equity)
- max daily loss: once equity is X% below the day's starting equity, flatten and stop for the day
- max drawdown: once equity is X% below STARTING_CAPITAL, stop permanently (needs a manual reset)
- max open positions, max orders per day, absolute max order value
- kill switch: a file named KILL_SWITCH in state/ blocks every new order
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from .charges import round_trip
from .config import RiskConfig

log = logging.getLogger(__name__)


@dataclass
class RiskState:
    day: str | None = None
    day_start_equity: float | None = None
    orders_today: int = 0
    halted_day: str | None = None
    halted_reason: str | None = None
    permanent_halt: str | None = None


class RiskManager:
    def __init__(self, cfg: RiskConfig, state_file: Path | None = None, kill_file: Path | None = None,
                 product: str = "CNC", etf_tax_rates: bool = False):
        self.cfg = cfg
        self.state_file = state_file
        self.kill_file = kill_file
        self.product = product
        self.etf_tax_rates = etf_tax_rates
        self.state = RiskState()
        if state_file and state_file.exists():
            self.state = RiskState(**json.loads(state_file.read_text()))

    # ---- persistence ----
    def save(self):
        if self.state_file:
            self.state_file.write_text(json.dumps(asdict(self.state), indent=2))

    # ---- status ----
    def kill_switch_on(self) -> bool:
        return bool(self.kill_file and self.kill_file.exists())

    @property
    def halted_today(self) -> bool:
        return self.state.halted_day is not None and self.state.halted_day == self.state.day

    def blocked_reason(self) -> str | None:
        if self.kill_switch_on():
            return "kill switch is on"
        if self.state.permanent_halt:
            return f"permanently halted: {self.state.permanent_halt}"
        if self.halted_today:
            return f"halted for today: {self.state.halted_reason}"
        return None

    # ---- lifecycle ----
    def on_new_day(self, d: date | str, equity: float):
        d = str(d)
        if self.state.day != d:
            self.state.day = d
            self.state.day_start_equity = equity
            self.state.orders_today = 0
            self.save()

    def update_equity(self, equity: float) -> str | None:
        """Call after marking positions to market. Returns 'drawdown' or 'daily_loss' when a limit
        is breached (the caller must flatten), else None."""
        floor = self.cfg.starting_capital * (1 - self.cfg.max_drawdown_pct / 100)
        if equity <= floor and not self.state.permanent_halt:
            self.state.permanent_halt = (f"equity {equity:.2f} <= {floor:.2f} "
                                         f"({self.cfg.max_drawdown_pct}% below starting capital)")
            log.error("RISK: %s", self.state.permanent_halt)
            self.save()
            return "drawdown"
        start = self.state.day_start_equity
        if start and not self.halted_today and equity <= start * (1 - self.cfg.max_daily_loss_pct / 100):
            self.state.halted_day = self.state.day
            self.state.halted_reason = f"daily loss limit hit: equity {equity:.2f} vs day start {start:.2f}"
            log.error("RISK: %s", self.state.halted_reason)
            self.save()
            return "daily_loss"
        return None

    def on_order(self):
        self.state.orders_today += 1
        self.save()

    def reset_permanent_halt(self):
        self.state.permanent_halt = None
        self.save()

    # ---- the pre-trade check ----
    def size_entry(self, symbol: str, entry: float, stop: float, equity: float, buying_power: float,
                   n_open: int, product: str | None = None) -> tuple[int, str]:
        """Return (qty, reason). qty == 0 means the trade is blocked."""
        product = product or self.product
        why = self.blocked_reason()
        if why:
            return 0, why
        if n_open >= self.cfg.max_open_positions:
            return 0, f"max open positions ({self.cfg.max_open_positions}) reached"
        if self.state.orders_today + 2 > self.cfg.max_orders_per_day:   # entry + eventual exit
            return 0, f"max orders per day ({self.cfg.max_orders_per_day}) reached"
        risk_ps = abs(entry - stop)
        if entry <= 0 or risk_ps <= 0:
            return 0, "invalid entry/stop"
        allowed = equity * self.cfg.max_loss_per_trade_pct / 100
        if self.state.day_start_equity:
            used_today = max(0.0, self.state.day_start_equity - equity)
            room = self.state.day_start_equity * self.cfg.max_daily_loss_pct / 100 - used_today
            allowed = min(allowed, room)
        max_value = min(buying_power, equity * self.cfg.max_position_value_pct / 100, self.cfg.max_order_value_inr)
        qty = min(math.floor(allowed / risk_ps), math.floor(max_value / entry))
        # charges count toward the per-trade loss limit; shrink until it fits
        while qty > 0:
            cost = round_trip(qty * entry, qty * stop, product, symbol, self.etf_tax_rates).total
            if qty * risk_ps + cost <= allowed:
                break
            qty -= 1
        if qty <= 0:
            return 0, (f"too small: max loss Rs {allowed:.2f} cannot cover 1 unit "
                       f"(risk/unit Rs {risk_ps:.2f} + charges)")
        return qty, "ok"
