"""smart_agent: Claude as an intraday-to-swing trader. PAPER ONLY.

Runs every 15 minutes during market hours (one call to `tick()` per run). Each tick:
  1. marks positions to the latest 5-minute prices and enforces exits the code owns:
     stop, target, the trade's own time limit, and the 15:15 close for same-day trades
  2. scans the Nifty 100 with cheap rules (no Claude): unusual volume, breakouts, gaps,
     strong trend; and notes holdings that moved a lot
  3. only if there is something worth a look (and the day's Claude budget allows), asks
     Claude. Holdings-only reviews use a small model; new entries use the large model with
     web search for news
  4. the code checks every Claude decision before it becomes a paper order (see enforce())

How it tries to trade like a professional desk, within what a small account can do:
  - edge after costs: a buy needs an expected move worth at least 3x its round-trip
    charges, and a reward at least 1.5x the risk to the stop
  - bet size: risk per trade 3% of equity, with simulated margin: 5x MIS for same-day trades and
    2x MTF for swing trades (4x before Nov 12) (interest about 0.04% a day on the funded part), max 3 positions
  - also trades the index through NIFTYBEES (Nifty 50) and BANKBEES (Bank Nifty)
  - a daily loss limit (6%) and the account-wide 20% drawdown halt
  - market mood: when NIFTYBEES is below its 200-day average, risk per trade is halved
  - keeping score: every trade records its setup and horizon; a setup+horizon pair
    with 8+ closed trades and negative average profit after charges is switched off
State lives in state/agent.json (plain JSON).
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from .charges import leg_charges
from .sources import SOURCES, search_urls, search_errors

log = logging.getLogger(__name__)

NAME = "smart_agent"
OPEN, LAST_ENTRY, SAME_DAY_EXIT, CLOSE = time(9, 15), time(14, 45), time(15, 15), time(15, 30)
MAX_POSITIONS = 3
_SAME_DAY_RISK = float(os.environ.get("AGENT_SAME_DAY_RISK", "0.03"))
RISK = {"scalp": _SAME_DAY_RISK, "intraday": _SAME_DAY_RISK,
        "swing": float(os.environ.get("AGENT_SWING_RISK", "0.03"))}
MAX_POSITION_PCT = 0.5
# Zerodha MIS (same-day) margin, simulated: 1 = no margin. With 5, a same-day position can be
# up to 5x the cash it blocks; the rest is a loan repaid at the sale. Swing trades never use margin.
MIS_LEVERAGE = max(1.0, min(5.0, float(os.environ.get("AGENT_MIS_LEVERAGE", "5"))))
# Zerodha MTF (margin trading facility) for swing trades, simulated: the funded part pays interest
# of about 0.04% a day (check current rate). 4x is the top of Zerodha's range; real MTF leverage varies by stock.
MTF_LEVERAGE = max(1.0, min(4.0, float(os.environ.get("AGENT_MTF_LEVERAGE", "2"))))   # 2x since Nov 12 (gap risk)
MTF_DAILY_INTEREST = 0.0004
INDEX_ETFS = ("NIFTYBEES", "BANKBEES")     # tradeable stand-ins for Nifty 50 and Bank Nifty
DAILY_LOSS_PCT = 0.06
HALT_EQUITY_PCT = 0.80
EDGE_MULT = 3.0              # expected gain must be >= 3x round-trip charges
MIN_REWARD_RISK = 1.5
SLIP = 0.0005                # 0.05% per side
BIG_MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
SMALL_MODEL = os.environ.get("CLAUDE_SMALL_MODEL") or "claude-haiku-5-5"
MAX_BIG_CALLS = int(os.environ.get("AGENT_MAX_BIG_CALLS", "6"))      # per day
MAX_SMALL_CALLS = int(os.environ.get("AGENT_MAX_SMALL_CALLS", "30"))  # per day
SCORE_MIN_TRADES = 8
Horizon = Literal["scalp", "intraday", "swing"]


# ---------------- Claude's answer format ----------------
class AgentBuy(BaseModel):
    symbol: str
    horizon: Horizon
    setup: str = Field(description="short label, e.g. 'volume breakout', 'news gap', 'trend pullback'")
    stop: float
    target: float
    max_minutes: int = Field(description="time limit for scalp/intraday trades in minutes; ignored for swing")
    expected_move_pct: float = Field(description="your honest expected gain in % if it works, after thinking about odds")
    reason: str
    margin: float = Field(default=0, description="margin multiple for this trade: 1 = no margin (own cash only), up to "
                          "5 for scalp/intraday and 2 for swing; 0 = the maximum. Use the full multiple only on your "
                          "cleanest, highest-conviction setups")


class AgentSell(BaseModel):
    symbol: str
    reason: str


class AgentPlan(BaseModel):
    sells: list[AgentSell] = Field(default_factory=list)
    buys: list[AgentBuy] = Field(default_factory=list)
    view: str = ""


SYSTEM = """You are a disciplined trader running a small paper account (about Rs 10,000) in NSE \
Nifty 100 stocks plus the index ETFs NIFTYBEES (Nifty 50) and BANKBEES (Bank Nifty), long only. \
Same-day trades use 5x intraday margin and swing trades up to 4x margin (with interest), so size \
is set by the risk to your stop, not by cash. You decide each trade's horizon yourself:
- scalp: minutes to an hour (a sharp news or volume move), closed the same day
- intraday: hold for the day, closed by 15:15
- swing: days to a few weeks
Think like a professional desk: trade only when the odds and the size of the move clearly beat \
costs; most of the time the right answer is to do nothing. Charges are about 0.06% per side for \
same-day trades and about 0.3% round trip plus Rs 15 for swing trades. Use web search for fresh, \
dated news (results, orders, guidance, block deals, regulatory action) from sources such as \
""" + SOURCES + """. Prefer official filings over opinion. \
For each buy give a stop below the price, a target above it, a time limit for scalp/intraday, \
the setup name, and an honest expected_move_pct. Sell holdings whose reason to hold has gone. \
Keep reasons to one or two sentences. Never invent prices: use the numbers given."""


# ---------------- state ----------------
@dataclass
class Pos:
    symbol: str
    qty: int
    entry: float
    stop: float
    target: float
    horizon: str
    setup: str
    opened: str
    deadline: str | None
    product: str
    entry_charges: float
    reason: str = ""


@dataclass
class State:
    cash: float = 10000.0
    start_capital: float = 10000.0
    positions: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    day: str = ""
    day_start_equity: float = 10000.0
    calls: dict = field(default_factory=lambda: {"big": 0, "small": 0})
    last_prices: dict = field(default_factory=dict)
    halted: str = ""
    log: list = field(default_factory=list)

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self.last_prices.get(s, p["entry"]) - p.get("loan", 0.0)
                               for s, p in self.positions.items())


def load_state(path: Path, start=10000.0) -> State:
    if path.exists():
        d = json.loads(path.read_text())
        return State(**d)
    return State(cash=start, start_capital=start, day_start_equity=start)


def save_state(st: State, path: Path):
    st.log = st.log[-300:]
    path.write_text(json.dumps(asdict(st), indent=1, default=str))


# ---------------- scoring: drop setups that don't pay ----------------
def disabled_setups(trades: list) -> set:
    by: dict = {}
    for t in trades:
        by.setdefault((t["setup"].lower(), t["horizon"]), []).append(t["net"])
    return {k for k, v in by.items() if len(v) >= SCORE_MIN_TRADES and sum(v) / len(v) < 0}


def scorecard(trades: list) -> list[dict]:
    by: dict = {}
    for t in trades:
        by.setdefault((t["setup"].lower(), t["horizon"]), []).append(t["net"])
    return [{"setup": k[0], "horizon": k[1], "trades": len(v), "win_rate": round(sum(x > 0 for x in v) / len(v), 2),
             "avg_net": round(sum(v) / len(v), 2)} for k, v in sorted(by.items())]


# ---------------- costs ----------------
def product_for(h: str) -> str:
    return "CNC" if h == "swing" else "MIS"


def round_trip_cost(value: float, product: str, symbol: str) -> float:
    return leg_charges(value, "BUY", product, symbol).total + leg_charges(value, "SELL", product, symbol).total


# ---------------- rule-based scan (free) ----------------
def scan(bars: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], now: datetime, held: set) -> list[dict]:
    """Candidates worth Claude's attention. bars: today's 5-minute bars; daily: daily bars."""
    out = []
    for s, df in bars.items():
        if df.empty:
            continue
        is_index = s in INDEX_ETFS
        d = daily.get(s)
        today = df[df.index.date == now.date()]
        if today.empty or d is None or len(d) < 60:
            continue
        last = float(today["close"].iloc[-1])
        prev_close = float(d["close"].iloc[-2]) if d.index[-1].date() == now.date() else float(d["close"].iloc[-1])
        day_ret = (last / prev_close - 1) * 100
        vol_today = float(today["volume"].sum())
        mins = max(5, (datetime.combine(now.date(), now.time()) - datetime.combine(now.date(), OPEN)).seconds / 60)
        avg_daily_vol = float(d["volume"].iloc[-21:-1].mean())
        rel_vol = vol_today / max(1.0, avg_daily_vol * mins / 375)
        hi20 = float(d["high"].iloc[-21:-1].max())
        sma50 = float(d["close"].iloc[-50:].mean())
        r30 = (last / float(today["close"].iloc[-7]) - 1) * 100 if len(today) >= 7 else 0.0
        tags = []
        k = 0.5 if is_index else 1.0       # an index moves about half as much as a single stock
        if rel_vol >= 2.5 and abs(day_ret) >= 1.5 * k:
            tags.append("unusual volume")
        if last > hi20 and rel_vol >= (1.0 if is_index else 1.5):
            tags.append("20-day breakout")
        if abs(r30) >= 1.2 * k:
            tags.append("sharp 30-min move")
        if is_index and tags:
            tags.append("index ETF (Nifty 50)" if s == "NIFTYBEES" else "index ETF (Bank Nifty)")
        if s in held and abs(day_ret) >= 2:
            tags.append("holding moved")
        if tags:
            out.append({"symbol": s, "last": round(last, 2), "day_ret_pct": round(day_ret, 2),
                        "rel_volume": round(rel_vol, 1), "ret_30m_pct": round(r30, 2),
                        "above_50dma": last > sma50, "high_20d": round(hi20, 2), "tags": tags})
    out.sort(key=lambda r: (-len(r["tags"]), -abs(r["day_ret_pct"])))
    return out[:12]


# ---------------- enforce Claude's plan ----------------
def enforce(plan: AgentPlan, st: State, prices: dict, now: datetime, market_up: bool,
            equity: float | None = None) -> tuple[list, list, list]:
    """Returns (sells, buys, rejected) where buys carry the computed qty."""
    sells, buys, rejected = [], [], []
    for x in plan.sells:
        if x.symbol in st.positions and x.symbol not in [s.symbol for s in sells]:
            sells.append(x)
    slots = MAX_POSITIONS - (len(st.positions) - len(sells))
    off = disabled_setups(st.trades)
    eq = st.equity() if equity is None else equity
    for b in plan.buys:
        px = prices.get(b.symbol)
        why = None
        if px is None:
            why = "no price"
        elif b.symbol in st.positions:
            why = "already held"
        elif slots <= 0:
            why = "no free slot"
        elif b.horizon != "swing" and now.time() >= LAST_ENTRY:
            why = "too late in the day for a same-day trade"
        elif not (b.stop < px < b.target):
            why = "stop/target not around the price"
        elif (b.target - px) < MIN_REWARD_RISK * (px - b.stop):
            why = f"reward under {MIN_REWARD_RISK}x risk"
        elif (b.setup.lower(), b.horizon) in off:
            why = f"setup '{b.setup}' ({b.horizon}) switched off: losing after {SCORE_MIN_TRADES}+ trades"
        if why is None:
            risk = RISK[b.horizon] * (1 if market_up else 0.5)
            entry = px * (1 + SLIP)
            per_share = entry - b.stop
            lev = leverage_for(b)
            qty = math.floor(min(eq * risk / per_share, eq * MAX_POSITION_PCT * lev / entry, st.cash * lev / entry))
            if qty < 1:
                why = "position too small for the risk limits"
            else:
                value = qty * entry
                cost = round_trip_cost(value, product_for(b.horizon), b.symbol)
                exp_gain = value * min(b.expected_move_pct, (b.target / px - 1) * 100) / 100
                if exp_gain < EDGE_MULT * cost:
                    why = f"expected gain Rs {exp_gain:.0f} under {EDGE_MULT:.0f}x charges Rs {cost:.0f}"
                else:
                    buys.append((b, qty, entry))
                    slots -= 1
                    continue
        rejected.append((b.symbol, why))
    return sells, buys, rejected


def leverage_for(b) -> float:
    """Margin multiple for a buy: the one Claude chose, capped at the product's maximum (0 = maximum)."""
    top = MIS_LEVERAGE if b.horizon != "swing" else MTF_LEVERAGE
    want = float(getattr(b, "margin", 0) or 0)
    return top if want < 1 else min(top, want)


# ---------------- order simulation ----------------
def open_pos(st: State, b: AgentBuy, qty: int, entry: float, now: datetime):
    entry = round(entry, 2)                       # exchange prices have 2 decimals; keeps the books exact
    prod = product_for(b.horizon)
    ch = leg_charges(qty * entry, "BUY", prod, b.symbol).total
    lev = leverage_for(b)
    loan = round(qty * entry * (1 - 1 / lev), 2)
    st.cash -= qty * entry - loan + ch
    dl = None
    if b.horizon != "swing":
        lim = now + timedelta(minutes=max(10, b.max_minutes))
        cut = datetime.combine(now.date(), SAME_DAY_EXIT)
        dl = min(lim, cut).isoformat(timespec="minutes")
    st.positions[b.symbol] = asdict(Pos(b.symbol, qty, round(entry, 2), b.stop, b.target, b.horizon, b.setup,
                                        now.isoformat(timespec="minutes"), dl, prod, round(ch, 2), b.reason[:200]))
    st.positions[b.symbol]["loan"] = loan
    st.log.append(f"{now:%m-%d %H:%M} BUY {qty} {b.symbol} @ {entry:.2f} [{b.horizon}/{b.setup}] stop {b.stop} target {b.target}")


def close_pos(st: State, sym: str, price: float, now: datetime, reason: str) -> dict:
    p = st.positions.pop(sym)
    px = round(price * (1 - SLIP), 2)
    ch = leg_charges(p["qty"] * px, "SELL", p["product"], sym).total
    interest = 0.0
    if p.get("loan") and p["horizon"] == "swing":
        days = max(1, (now.date() - datetime.fromisoformat(p["opened"]).date()).days)
        interest = round(p["loan"] * MTF_DAILY_INTEREST * days, 2)
    ch += interest
    st.cash += p["qty"] * px - p.get("loan", 0.0) - ch
    gross = p["qty"] * (px - p["entry"])
    t = {"symbol": sym, "qty": p["qty"], "entry": p["entry"], "exit": round(px, 2), "opened": p["opened"],
         "closed": now.isoformat(timespec="minutes"), "horizon": p["horizon"], "setup": p["setup"],
         "gross": round(gross, 2), "charges": round(p["entry_charges"] + ch, 2),
         "net": round(gross - p["entry_charges"] - ch, 2), "reason": reason[:200]}
    st.trades.append(t)
    st.log.append(f"{now:%m-%d %H:%M} SELL {p['qty']} {sym} @ {px:.2f} net {t['net']:+.2f} ({reason[:60]})")
    return t


def manage_exits(st: State, bars: dict[str, pd.DataFrame], now: datetime) -> list[dict]:
    """Stops, targets and time limits, checked on the 5-minute bars since the last tick."""
    closed = []
    for sym in list(st.positions):
        p = st.positions[sym]
        df = bars.get(sym)
        if df is None or df.empty:
            continue
        new = df[df.index > pd.Timestamp(p["opened"])]
        for t, r in new.iterrows():
            if r["low"] <= p["stop"]:
                closed.append(close_pos(st, sym, min(p["stop"], r["open"]), now, "stop")); break
            if r["high"] >= p["target"]:
                closed.append(close_pos(st, sym, max(p["target"], r["open"]), now, "target")); break
        else:
            last = float(df["close"].iloc[-1])
            if p["deadline"] and now >= datetime.fromisoformat(p["deadline"]):
                closed.append(close_pos(st, sym, last, now, "time limit" if now.time() < SAME_DAY_EXIT else "15:15 same-day close"))
    return closed


# ---------------- Claude ----------------
def ask(client, model: str, prompt: str, search: bool) -> tuple[AgentPlan, dict]:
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
    parsed = client.messages.parse(output_format=AgentPlan, messages=[{"role": "user", "content": content}], **kw)
    u = getattr(parsed, "usage", None)
    if u is not None:
        usage["input"] += u.input_tokens; usage["output"] += u.output_tokens
    if parsed.parsed_output is None:
        raise RuntimeError("no usable plan")
    return parsed.parsed_output, usage


# ---------------- one tick ----------------
def tick(st: State, bars: dict[str, pd.DataFrame], daily: dict[str, pd.DataFrame], now: datetime,
         client=None) -> dict:
    """One 15-minute decision step. Returns a summary for logs/Telegram."""
    rep = {"time": now.isoformat(timespec="minutes"), "closed": [], "opened": [], "rejected": [], "view": "",
           "asked": None, "candidates": []}
    if now.weekday() >= 5 or not (OPEN <= now.time() <= CLOSE):
        rep["skipped"] = "market closed"
        return rep
    today = now.date().isoformat()
    if st.day != today:
        st.day, st.day_start_equity, st.calls = today, st.equity(), {"big": 0, "small": 0}
    for s, df in bars.items():
        if not df.empty:
            st.last_prices[s] = float(df["close"].iloc[-1])
    rep["closed"] = manage_exits(st, bars, now)
    eq = st.equity()
    if eq <= st.start_capital * HALT_EQUITY_PCT and not st.halted:
        st.halted = f"equity Rs {eq:.0f} hit the 20% drawdown halt"
    day_loss = eq < st.day_start_equity * (1 - DAILY_LOSS_PCT)
    if st.halted or day_loss:
        rep["skipped"] = st.halted or "daily loss limit hit: no new trades today"
        return rep
    nb = daily.get("NIFTYBEES")
    market_up = bool(nb is not None and len(nb) >= 200 and nb["close"].iloc[-1] > nb["close"].iloc[-200:].mean())
    cands = scan(bars, daily, now, set(st.positions))
    rep["candidates"] = [c["symbol"] for c in cands]
    held = [{"symbol": s, "qty": p["qty"], "entry": p["entry"], "last": st.last_prices.get(s), "stop": p["stop"],
             "target": p["target"], "horizon": p["horizon"], "setup": p["setup"], "opened": p["opened"],
             "deadline": p["deadline"]} for s, p in st.positions.items()]
    new_entries_ok = now.time() < SAME_DAY_EXIT and len(st.positions) < MAX_POSITIONS
    entry_cands = [c for c in cands if c["symbol"] not in st.positions]
    if entry_cands and new_entries_ok and st.calls["big"] < MAX_BIG_CALLS:
        model, search, kind = BIG_MODEL, True, "big"
    elif held and any("holding moved" in c["tags"] or c["symbol"] in st.positions for c in cands) \
            and st.calls["small"] < MAX_SMALL_CALLS:
        model, search, kind = SMALL_MODEL, False, "small"
    else:
        return rep
    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            rep["skipped"] = "no ANTHROPIC_API_KEY"
            return rep
        import anthropic
        client = anthropic.Anthropic()
    prompt = (f"Time: {now:%Y-%m-%d %H:%M} IST. Market mood: NIFTYBEES {'above' if market_up else 'below'} its "
              f"200-day average{'' if market_up else ' (risk per trade is halved)'}.\n"
              f"Equity Rs {eq:.0f}, cash Rs {st.cash:.0f}, free slots {MAX_POSITIONS - len(st.positions)}. "
              f"New same-day trades allowed until {LAST_ENTRY:%H:%M}.\n"
              f"Holdings: {json.dumps(held) if held else 'none'}\n"
              f"Stocks flagged by the scanner (5-minute data): {json.dumps(cands) if cands else 'none'}\n"
              f"Your track record by setup: {json.dumps(scorecard(st.trades)) if st.trades else 'no trades yet'}\n"
              + ("" if kind == "big" else "Review the holdings only; do not propose buys."))
    if kind == "big":
        from .feeds import digest
        if (d := digest()):
            prompt += "\n\n" + d
    st.calls[kind] += 1
    try:
        plan, usage = ask(client, model, prompt, search)
    except Exception as e:
        log.error("smart_agent: Claude call failed: %s", e)
        rep["skipped"] = f"Claude call failed ({type(e).__name__}); no changes"
        return rep
    if kind == "small":
        plan.buys = []
    rep["asked"] = usage
    rep["view"] = plan.view
    prices = {c["symbol"]: c["last"] for c in cands} | {s: st.last_prices.get(s) for s in st.positions}
    sells, buys, rejected = enforce(plan, st, {k: v for k, v in prices.items() if v}, now, market_up)
    for x in sells:
        rep["closed"].append(close_pos(st, x.symbol, st.last_prices[x.symbol], now, f"claude: {x.reason}"))
    for b, qty, entry in buys:
        open_pos(st, b, qty, entry, now)
        rep["opened"].append({"symbol": b.symbol, "qty": qty, "entry": round(entry, 2), "horizon": b.horizon,
                              "setup": b.setup, "stop": b.stop, "target": b.target, "reason": b.reason,
                              "sources": usage.get("sources", [])[:8]})
    rep["rejected"] = rejected
    return rep
