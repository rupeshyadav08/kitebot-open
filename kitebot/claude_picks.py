"""Strategy E: "claude_picks", Claude as the decision maker. PAPER ONLY, an experiment.

Each evening after the close, Claude gets a snapshot of the Nifty 100 (price, trend and
momentum numbers), the open positions, and web search for recent news. It decides what to
sell, what to buy (with a stop loss), and which stops to raise.

The code, not Claude, enforces every limit:
  - buys only from the universe, only up to MAX_OPEN_POSITIONS, never a stock already held
  - each buy needs a stop below the price and no more than MAX_STOP_PCT below it
  - size comes from the risk manager (2% risk incl. charges, 50% of equity, Rs cap)
  - sells only of stocks actually held; stops can only be raised, never lowered
  - daily-loss and 20% drawdown halts, kill switch: unchanged
If the API call fails or the answer can't be read, it does nothing that day (holds, no buys).

Not backtestable: Claude has read news about past years, so a backtest would be meaningless.
Judge it only on paper results next to stock_momentum. Live mode refuses it.

Needs ANTHROPIC_API_KEY in .env (never paste it into chat). Model: CLAUDE_MODEL in .env.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .indicators import atr, sma
from .strategies import Entry, Exit, MoveStop, Strategy

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
MAX_STOP_PCT = 12.0


class Sell(BaseModel):
    symbol: str
    reason: str


class Buy(BaseModel):
    symbol: str
    stop_price: float
    reason: str


class RaiseStop(BaseModel):
    symbol: str
    new_stop: float


class Plan(BaseModel):
    sells: list[Sell] = Field(default_factory=list)
    buys: list[Buy] = Field(default_factory=list)
    raise_stops: list[RaiseStop] = Field(default_factory=list)
    market_view: str = ""


class PremarketPlan(BaseModel):
    """Morning review: may only reduce risk (cancel a queued buy, exit a holding at the open)."""
    cancel_buys: list[Sell] = Field(default_factory=list)
    exit_now: list[Sell] = Field(default_factory=list)
    market_view: str = ""


from .sources import SOURCES

SYSTEM = """You manage a small paper-trading account for an Indian retail investor: long-only NSE \
delivery (CNC) trades in Nifty 100 stocks, held for days to a few weeks, about Rs 10,000 of capital, \
at most {max_pos} positions. Each round trip costs about 0.5% in charges, so avoid needless churn.

Every evening after the close you get the market data and open positions. Use web search to check \
recent news (last 7 days) on the Indian market, on each holding, and on any stock you consider \
buying. Then decide:
- sells: holdings to exit at the next open, with the reason
- buys: up to the free slots, each with a stop_price below the last close (no more than {max_stop}% \
below). The system sizes the trade so the stop risks 2% of the account.
- raise_stops: optional higher stops for holdings (stops can never be lowered)

Doing nothing is a valid and often the best answer. Base decisions on specific evidence (trend, \
momentum, dated news), not on hunches, and keep each reason to one or two sentences. Good news \
sources: """ + SOURCES + """. Prefer official filings over opinion."""

PREMARKET_SYSTEM = """You review a small paper-trading account for an Indian retail investor (long-only \
NSE delivery trades in Nifty 100 stocks, held for days to weeks) about 30 minutes before the market \
opens at 9:15 IST. Last evening's decisions were made on the previous close.

Use web search to check news since that close (overnight and, after a weekend or holiday, the whole \
break): global markets, GIFT Nifty, major Indian events, and company news on each queued buy and \
each holding. Then decide only:
- cancel_buys: queued buys to cancel, with the reason
- exit_now: holdings to sell at today's open, with the reason

You cannot add buys or change stops in the morning. Act only on specific, dated, material news \
(a results shock, fraud or regulatory action, a sharp global sell-off, a major policy event). \
Ordinary noise is not a reason; keeping last evening's plan is the normal answer. Keep each reason to \
one or two sentences. Good news sources: """ + SOURCES + """."""


def snapshot(hist: dict[str, pd.DataFrame], t, symbols) -> list[dict]:
    rows = []
    for s in symbols:
        df = hist.get(s)
        if df is None or len(df) < 30 or df.index[-1] != t:
            continue
        r = df.iloc[-1]

        def ret(n):
            return round(float(df["close"].iloc[-1] / df["close"].iloc[-1 - n] - 1) * 100, 1) if len(df) > n else None
        rows.append({"symbol": s, "close": round(float(r["close"]), 2), "ret_1w_pct": ret(5), "ret_1m_pct": ret(21),
                     "ret_6m_pct": ret(126),
                     "above_200dma": bool(np.isfinite(r["sma200"]) and r["close"] > r["sma200"]),
                     "pct_below_52w_high": round(float((1 - r["close"] / r["hi52"]) * 100), 1) if np.isfinite(r["hi52"]) else None,
                     "atr_pct": round(float(r["atr"] / r["close"] * 100), 2) if np.isfinite(r["atr"]) else None,
                     "avg_value_cr": round(float(r["adv"] / 1e7), 1) if np.isfinite(r["adv"]) else None})
    return rows


class ClaudePicks(Strategy):
    name = "claude_picks"
    paper_only = True
    no_backtest = True
    tolerate_missing = True

    def __init__(self, symbols=None, market="NIFTYBEES", max_positions=2, max_price=2500.0, client=None,
                 model=None, recent_days=4, max_continuations=4, membership=None):
        if symbols is None:
            from .universe import load_universe
            symbols, _ = load_universe(None)
        self.stocks = [s for s in symbols if s != market]
        self.market = market
        self.symbols = self.stocks + [market]
        self.max_positions, self.max_price = max_positions, max_price
        self.model = model or os.environ.get("CLAUDE_MODEL") or DEFAULT_MODEL
        self.recent_days, self.max_continuations = recent_days, max_continuations
        self._client = client
        self.warmup = 30
        self.last_plan: dict | None = None

    def __getstate__(self):              # the API client is not saved with paper state
        d = dict(self.__dict__)
        d["_client"] = None
        return d

    @property
    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()     # reads ANTHROPIC_API_KEY from the environment
        return self._client

    def prepare(self, data):
        out = {}
        for s, df in data.items():
            df = df.copy()
            df["sma200"] = sma(df["close"], 200)
            df["hi52"] = df["high"].rolling(252, min_periods=60).max()
            df["adv"] = sma(df["close"] * df["volume"], 20)
            df["atr"] = atr(df, 20)
            out[s] = df
        return out

    # ---- Claude calls ----
    def _system(self):
        return SYSTEM.format(max_pos=self.max_positions, max_stop=MAX_STOP_PCT)

    def _ask(self, prompt: str, output=Plan, system: str | None = None):
        system = system or self._system()
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": int(os.environ.get("SEARCH_MAX_USES", "10"))}]
        msgs = [{"role": "user", "content": prompt}]
        resp = self.client.messages.create(model=self.model, max_tokens=16000, system=system,
                                           thinking={"type": "adaptive"}, tools=tools, messages=msgs)
        self._log_search(resp)
        n = 0
        while resp.stop_reason == "pause_turn" and n < self.max_continuations:
            # keep everything so far; the server resumes from the paused assistant turn
            msgs = msgs + [{"role": "assistant", "content": resp.content}]
            resp = self.client.messages.create(model=self.model, max_tokens=16000, system=system,
                                               thinking={"type": "adaptive"}, tools=tools, messages=msgs)
            self._log_search(resp)
            n += 1
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude declined the request")
        notes = "\n".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        parsed = self.client.messages.parse(
            model=self.model, max_tokens=4000, system=system, output_format=output,
            messages=[{"role": "user", "content": prompt + "\n\nYour research and reasoning:\n" + notes +
                       "\n\nNow give your final decisions in the required format."}])
        if parsed.stop_reason == "refusal" or parsed.parsed_output is None:
            raise RuntimeError("no usable plan returned")
        return parsed.parsed_output

    @staticmethod
    def _log_search(resp):
        """Print one line per web search so failures are visible in the daily log."""
        for b in getattr(resp, "content", None) or []:
            if getattr(b, "type", "") != "web_search_tool_result":
                continue
            c = getattr(b, "content", None)
            code = getattr(c, "error_code", None) if not isinstance(c, list) else None
            if code is None and isinstance(c, dict):
                code = c.get("error_code")
            if code:
                print(f"[claude_picks] web search failed: {code}")
            else:
                print(f"[claude_picks] web search ok: {len(c) if isinstance(c, list) else '?'} results")

    def on_bar(self, t, hist, positions):
        mk = hist.get(self.market)
        if mk is None or mk.empty or mk.index[-1] != t:
            return []
        if (pd.Timestamp.now().normalize() - t.normalize()).days > self.recent_days:
            return []                    # old bar being replayed: never ask Claude about the past
        snap = snapshot(hist, t, self.stocks)
        prices = {r["symbol"]: r["close"] for r in snap}
        held = [{"symbol": s, "qty": p.qty, "entry_price": round(p.entry_price, 2), "entry_date": str(p.entry_time.date()),
                 "last_close": prices.get(s), "stop": round(p.stop, 2)} for s, p in positions.items()]
        m = mk.iloc[-1]
        prompt = (f"Date: {t.date()} (after the close). Free slots: {self.max_positions - len(positions)}.\n"
                  f"Market proxy NIFTYBEES: close {m['close']:.2f}, 200-day average "
                  f"{m['sma200']:.2f}.\n\nOpen positions:\n{json.dumps(held) if held else 'none'}\n\n"
                  f"Nifty 100 snapshot:\n{json.dumps(snap)}")
        from .feeds import digest
        if (d := digest()):
            prompt += "\n\n" + d
        try:
            plan = self._ask(prompt)
        except Exception as e:
            log.error("claude_picks: Claude call failed, doing nothing today: %s", e)
            print(f"  Claude call failed ({e}); holding, no new buys today")
            self.last_plan = {"date": str(t.date()), "error": str(e)}
            return []
        self.last_plan = {"date": str(t.date()), **plan.model_dump()}
        return self.enforce(plan, positions, prices)

    def enforce(self, plan: Plan, positions, prices) -> list:
        """Turn Claude's plan into signals, dropping anything outside the rules."""
        sigs: list = []
        sold = set()
        for s in plan.sells:
            if s.symbol in positions and s.symbol not in sold:
                sigs.append(Exit(s.symbol, f"claude: {s.reason}"[:200]))
                sold.add(s.symbol)
        for r in plan.raise_stops:
            if r.symbol in positions and r.symbol not in sold and r.new_stop < prices.get(r.symbol, 0):
                sigs.append(MoveStop(r.symbol, float(r.new_stop), "claude"))
        slots = self.max_positions - (len(positions) - len(sold))
        for b in plan.buys:
            if slots <= 0:
                break
            px = prices.get(b.symbol)
            if (px is None or b.symbol in positions or b.symbol == self.market or px > self.max_price
                    or not (px * (1 - MAX_STOP_PCT / 100) <= b.stop_price < px)):
                log.warning("claude_picks: dropped buy %s (stop %.2f, price %s)", b.symbol, b.stop_price, px)
                continue
            sigs.append(Entry(b.symbol, "BUY", stop=float(b.stop_price), ref_price=float(px),
                              reason=f"claude: {b.reason}"[:200]))
            slots -= 1
        return sigs


def _register():
    from .strategies import STRATEGIES
    STRATEGIES.setdefault("claude_picks", ClaudePicks)


_register()
