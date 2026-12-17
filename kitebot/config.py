"""Settings loaded from a local .env file. Secrets are never printed or logged."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _float(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


def _int(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v not in (None, "") else default


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v in (None, ""):
        return default
    return v.strip().lower() == "true"


@dataclass(frozen=True)
class RiskConfig:
    starting_capital: float = 3000.0
    max_loss_per_trade_pct: float = 2.0
    max_daily_loss_pct: float = 5.0
    max_open_positions: int = 1
    max_drawdown_pct: float = 20.0
    max_orders_per_day: int = 6
    max_position_value_pct: float = 100.0
    max_order_value_inr: float = 3000.0


@dataclass(frozen=True)
class Settings:
    api_key: str | None
    api_secret: str | None
    redirect_port: int
    live_enabled: bool
    data_source: str
    root: Path
    risk: RiskConfig
    slippage_pct: float
    limit_buffer_pct: float
    monthly_fixed_cost: float
    etf_tax_rates: bool

    @property
    def state_dir(self) -> Path:
        p = self.root / "state"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def data_dir(self) -> Path:
        p = self.root / "data"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def reports_dir(self) -> Path:
        p = self.root / "reports"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def kill_file(self) -> Path:
        return self.state_dir / "KILL_SWITCH"

    def __repr__(self) -> str:  # never leak secrets into logs
        return f"Settings(data_source={self.data_source!r}, live_enabled={self.live_enabled}, risk={self.risk})"


def load_settings(env_path: str | os.PathLike | None = None, root: str | os.PathLike | None = None) -> Settings:
    root_path = Path(root) if root else Path.cwd()
    load_dotenv(env_path or root_path / ".env", override=False)
    risk = RiskConfig(
        starting_capital=_float("STARTING_CAPITAL", 3000.0),
        max_loss_per_trade_pct=_float("MAX_LOSS_PER_TRADE_PCT", 2.0),
        max_daily_loss_pct=_float("MAX_DAILY_LOSS_PCT", 5.0),
        max_open_positions=_int("MAX_OPEN_POSITIONS", 1),
        max_drawdown_pct=_float("MAX_DRAWDOWN_PCT", 20.0),
        max_orders_per_day=_int("MAX_ORDERS_PER_DAY", 6),
        max_position_value_pct=_float("MAX_POSITION_VALUE_PCT", 100.0),
        max_order_value_inr=_float("MAX_ORDER_VALUE_INR", 3000.0),
    )
    return Settings(
        api_key=os.getenv("KITE_API_KEY") or None,
        api_secret=os.getenv("KITE_API_SECRET") or None,
        redirect_port=_int("KITE_REDIRECT_PORT", 5000),
        live_enabled=_bool("LIVE_TRADING_ENABLED", False),
        data_source=os.getenv("DATA_SOURCE", "yfinance").strip().lower(),
        root=root_path,
        risk=risk,
        slippage_pct=_float("SLIPPAGE_PCT", 0.05),
        limit_buffer_pct=_float("LIMIT_BUFFER_PCT", 0.5),
        monthly_fixed_cost=_float("MONTHLY_FIXED_COST_INR", 0.0),
        etf_tax_rates=_bool("ETF_TAX_RATES", False),
    )
