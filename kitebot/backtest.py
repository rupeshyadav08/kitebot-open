"""Backtester: replays historical bars through SimEngine and reports results."""
from __future__ import annotations

import numpy as np
import pandas as pd

from .config import RiskConfig
from .engine import SimEngine
from .risk import RiskManager
from .strategies import Strategy


def run_backtest(strategy: Strategy, data: dict[str, pd.DataFrame], risk_cfg: RiskConfig,
                 slippage_pct: float = 0.05, monthly_fixed_cost: float = 0.0, etf_tax_rates: bool = False):
    data = strategy.prepare({s: data[s] for s in strategy.symbols if s in data and not data[s].empty})
    risk = RiskManager(risk_cfg, product=strategy.product, etf_tax_rates=etf_tax_rates)
    eng = SimEngine(strategy, risk, slippage_pct, monthly_fixed_cost, etf_tax_rates)
    times = sorted(set().union(*[df.index for df in data.values()]))
    pos = {s: 0 for s in data}
    eod = {}
    for s, df in data.items():
        d = pd.Series(df.index.normalize(), index=df.index)
        eod[s] = (d != d.shift(-1)).to_dict()
    for t in times:
        bars, hist, lbd = {}, {}, {}
        for s, df in data.items():
            i = pos[s]
            if i < len(df) and df.index[i] == t:
                bars[s] = df.iloc[i]
                lbd[s] = eod[s][t]
                pos[s] = i + 1
            hist[s] = df.iloc[:pos[s]]
        eng.step(t, bars, hist, lbd)
        if eng.stopped:
            break
    return summarize(eng)


def summarize(eng: SimEngine) -> dict:
    eq = pd.Series(dict(eng.equity_curve)).astype(float)
    trades = pd.DataFrame([t.__dict__ for t in eng.trades])
    start = eng.risk.cfg.starting_capital
    res = {"engine": eng, "equity": eq, "trades": trades}
    if eq.empty:
        res["stats"] = {}
        return res
    dd = eq / eq.cummax() - 1
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    monthly = eq.resample("ME").last().pct_change().dropna()
    first_m = eq.resample("ME").last().iloc[0] / start - 1 if len(eq) else 0
    monthly = pd.concat([pd.Series([first_m], index=[eq.resample("ME").last().index[0]]), monthly])
    n = len(trades)
    gross = trades["gross"].sum() if n else 0.0
    charges = trades["charges"].sum() if n else 0.0
    stats = {
        "period": f"{eq.index[0].date()} to {eq.index[-1].date()}",
        "start_equity": start,
        "end_equity": round(eq.iloc[-1], 2),
        "total_return_pct": round((eq.iloc[-1] / start - 1) * 100, 2),
        "cagr_pct": round(((eq.iloc[-1] / start) ** (1 / years) - 1) * 100, 2) if eq.iloc[-1] > 0 else -100.0,
        "max_drawdown_pct": round(dd.min() * 100, 2),
        "trades": n,
        "win_rate_pct": round((trades["net"] > 0).mean() * 100, 1) if n else 0.0,
        "avg_net_per_trade": round(trades["net"].mean(), 2) if n else 0.0,
        "gross_pnl": round(gross, 2),
        "charges_paid": round(charges, 2),
        "fixed_costs_paid": round(eng.fixed_costs_paid, 2),
        "charges_pct_of_gross": round(charges / gross * 100, 1) if gross > 0 else None,
        "profit_factor": (round(trades.loc[trades.net > 0, "net"].sum() / -trades.loc[trades.net < 0, "net"].sum(), 2)
                          if n and (trades.net < 0).any() else None),
        "positive_months_pct": round((monthly > 0).mean() * 100, 1) if len(monthly) else None,
        "median_month_pct": round(monthly.median() * 100, 2) if len(monthly) else None,
        "worst_month_pct": round(monthly.min() * 100, 2) if len(monthly) else None,
        "best_month_pct": round(monthly.max() * 100, 2) if len(monthly) else None,
        "blocked_entries": sum(1 for e in eng.events if e[1] == "BLOCKED"),
        "stopped_by_drawdown": eng.stopped,
    }
    res["stats"] = stats
    res["monthly"] = monthly
    return res


def buy_and_hold(df: pd.DataFrame, capital: float) -> float:
    """Benchmark: total return % of buying at the first open and holding (ignores charges)."""
    return round((df["close"].iloc[-1] / df["open"].iloc[0] - 1) * 100, 2)


def synthetic_data(symbols, n=1500, freq="B", seed=7, drift=0.0003, vol=0.011, start="2020-01-01",
                   intraday=False) -> dict[str, pd.DataFrame]:
    """Random-walk OHLC data for demos and tests only. Results on it mean nothing."""
    rng = np.random.default_rng(seed)
    out = {}
    for k, s in enumerate(symbols):
        if intraday:
            days = pd.bdate_range(start, periods=max(n // 75, 1))
            idx = pd.DatetimeIndex([d + pd.Timedelta(hours=9, minutes=15 + 5 * i) for d in days for i in range(75)])
        else:
            idx = pd.bdate_range(start, periods=n)
        r = rng.normal(drift, vol, len(idx))
        close = 100 * (1 + k * 0.5) * np.exp(np.cumsum(r))
        open_ = close * np.exp(rng.normal(0, vol / 3, len(idx)))
        hi = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, vol / 2, len(idx))))
        lo = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, vol / 2, len(idx))))
        out[s] = pd.DataFrame({"open": open_, "high": hi, "low": lo, "close": close,
                               "volume": rng.integers(1e4, 1e6, len(idx))}, index=idx)
    return out
