"""smart_bot: the ONE trading bot (since 2026-11-05). It trades on paper.

Replaces stock_momentum, claude_picks, smart_agent, options_bot and value_bot with a single
Rs 30,000 account and a single brain. Every 15 minutes in market hours:
  1. Rules first, no Claude: stops, targets, time limits, the 15:15 same-day close, option
     invalidation levels (15-minute close through the level the bot set when buying), expiry exits.
  2. Cheap scans: a fixed 15-stock watchlist + NIFTYBEES/BANKNIFTY ETFs (volume, breakouts, sharp moves),
     and Nifty / Bank Nifty option premiums (real Kite quotes when connected, else estimates).
  3. One research call (large model + web search + news feeds) sees everything together and picks
     the single best use of the money: a call or put, an intraday/swing stock trade, or nothing.
     Routine looks use Sonnet; Opus makes the call on breakouts, while holding, and on any buy idea.
     While holding, research calls are spaced 45 minutes apart; in between a small model only
     watches (it cannot buy or sell).
  4. The code checks every decision before it becomes a paper order.

Discipline the code enforces:
  - at most 3 open positions in total (at most 2 options)
  - one trade may use at most 50% of equity (premium for options, margin for stocks)
  - stocks: 3% risk to the stop (halved when NIFTYBEES is below its 200-day average), simulated
    up to 5x MIS same-day / 2x MTF swing margin, chosen per trade, reward >= 1.5x risk, expected gain >= 3x charges
  - options: buy only (the most you can lose is the premium), stop 15-70%, target >= 1.5x stop,
    default stop about 40% and target about 80% (Nov 25 backtest: -40/+80 beat -30/+60, because the
    failed-breakout exit cuts most losers before the stop; a wider target lets trend days run),
    and once an option has been up 40% the code raises its stop to lock +20% (profit lock),
    no buys before 10:15 after an opening gap above 1%, no buys after 14:45
  - daily loss limit 10% (no new trades that day); 20% drawdown halts the account
State lives in state/brain.json.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd
from pydantic import BaseModel, Field

from . import agent as A
from . import options_bot as O
from .sources import SOURCES, search_errors, search_urls

log = logging.getLogger(__name__)

NAME = "smart_bot"
START_CAPITAL = 30000.0
MAX_POSITIONS = 3
MAX_TRADE_PCT = O.MAX_TRADE_PCT
DAILY_LOSS_PCT = float(os.environ.get("BOT_DAILY_LOSS_PCT", "0.10"))   # 10% since Nov 12; was 6%
HALT_EQUITY_PCT = 0.80
BIG_MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
SMALL_MODEL = os.environ.get("CLAUDE_SMALL_MODEL") or "claude-haiku-5-5"
SCOUT_MODEL = os.environ.get("CLAUDE_SCOUT_MODEL") or "claude-sonnet-5-5"   # routine research (Nov 12)
MAX_BIG_CALLS = int(os.environ.get("BOT_MAX_BIG_CALLS", "10"))
MAX_SMALL_CALLS = int(os.environ.get("BOT_MAX_SMALL_CALLS", "24"))
MAX_ENTRIES_PER_DAY = int(os.environ.get("BOT_MAX_TRADES_PER_DAY", "99"))   # no daily trade cap since Nov 12; was 2
MAX_LOSSES_PER_DAY = 2           # two losing trades and the day is over
BIG_GAP_HOLDING = timedelta(minutes=int(os.environ.get("BOT_BIG_GAP_MIN", "45")))
LATE_RESERVE = int(os.environ.get("BOT_LATE_RESERVE", "2"))   # research calls kept for 13:00-14:45
LATE_START = time(13, 0)
BIG_GAP_IDLE = timedelta(minutes=int(os.environ.get("BOT_BIG_GAP_IDLE_MIN", "45")))   # flat, no new setup
# list prices, US$ per million tokens (input, output) and per web search; an estimate of the bill
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0)}
SEARCH_USD = 0.01


def setup_trigger(snap: dict, cands: list) -> str:
    """What the code sees that is worth a research call: an index closing beyond its opening range on a
    finished 15-minute candle, and the top scanner names. Empty = nothing new to research."""
    parts = []
    for u in O.UNDERLYINGS:
        x = snap.get(u) or {}
        rng, closes = x.get("opening_range_30m"), x.get("last_15m_closes") or []
        if rng and closes and (rng[1] - rng[0]) / rng[0] * 100 >= O.MIN_RANGE_PCT:
            if closes[-1] > rng[1]:
                parts.append(f"{u}>range")
            elif closes[-1] < rng[0]:
                parts.append(f"{u}<range")
    parts += sorted(c["symbol"] for c in cands[:3])
    return ",".join(parts)


def cost_usd(model: str, usage) -> float:
    pin, pout = PRICES.get(model, (4.0, 20.0))
    tin = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) * 1.25 \
        + (getattr(usage, "cache_read_input_tokens", 0) or 0) * 0.1
    tout = getattr(usage, "output_tokens", 0) or 0
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu is not None else 0
    return (tin * pin + tout * pout) / 1e6 + searches * SEARCH_USD


def quick_watch(st: State, quotes, now: datetime) -> list[dict]:
    """Stop/target check on live option bids between the 15-minute ticks."""
    o = _o(st); n = len(o.trades)
    closed = O.watch_stops(o, quotes, now)
    _back(st, o, "option", n)
    for t in closed:
        t["type"] = "option"
    return closed


def big_calls_allowed(now: datetime) -> int:
    """Research calls usable so far today: keep LATE_RESERVE back until 13:00."""
    return MAX_BIG_CALLS - (LATE_RESERVE if now.time() < LATE_START else 0)


class Plan(BaseModel):
    stock_sells: list[A.AgentSell] = Field(default_factory=list)
    option_exits: list[O.OptExit] = Field(default_factory=list)
    option_buys: list[O.OptBuy] = Field(default_factory=list)
    stock_buys: list[A.AgentBuy] = Field(default_factory=list)
    view: str = ""


SYSTEM = """You run ONE paper trading account (Rs 30,000 to start, goal Rs 1,00,000) on NSE and you \
trade like a disciplined professional desk, not a gambler. Every 15 minutes you see the whole \
picture: Nifty and Bank Nifty with their option premiums, stocks from a fixed 15-stock liquid watchlist flagged by a scanner (only these can be bought), \
the index ETFs NIFTYBEES and BANKBEES, fresh news headlines, and your holdings. Choose the single \
best use of the money, or nothing:
- Options (buy only): calls (CE) for a rise, puts (PE) for a fall, on a trend day, a clean breakout \
after consolidation, a sharp reversal at a key level or a big news cue. Nifty expires weekly, Bank \
Nifty monthly; far out-of-the-money strikes are cheap but usually expire worthless and decay fast \
near expiry. Give every option buy an invalidation level (index level that proves the idea wrong).
- Stocks: scalp, intraday (closed by 15:15) or swing (days to weeks), long only, with a stop, \
target and time limit. Margin is your choice per trade (field margin): 1 = none, up to 5x for same-day \
and 2x for swing. Use full margin only on your cleanest, highest-conviction setups; use little or none \
when news risk, volatility or a gap makes the stop unreliable. Size is set by risk to the stop.
Playbook, from what has a tested edge (research notes in the repo):
- Main setup, opening-range breakout (ORB): the 9:15-9:45 range on Nifty/Bank Nifty. Act only on a \
15-minute CLOSE beyond the range, skip quiet days whose range is under 0.3% of the index \
(about 75 Nifty points; the code rejects them). After an opening gap above \
0.8%, take the breakout only in the gap's direction (gap down: a put on a close below the range low; \
gap up: a call on a close above the high) and only from 10:15; never trade against the gap. Put the invalidation at the other side of the range (or the breakout candle's low for a \
call). Aim for about 2x the risk. If neither hits, the code exits at 14:30. Most of the profit came \
from holding winners to that time exit, so do not sell a working trade early because the index stalls. \
A failed breakout is different: the code sells after two finished 15-minute closes back inside the range.
- Key levels: the snapshot has yesterday's and the 5-day high/low. In the 60-day backtest the best \
breakouts were the ones that ALSO cleared yesterday's high or the 5-day high (for a put: the low), \
so treat that as extra confirmation. A breakout still under those levels was weaker but still \
profitable on average, so do not skip it just for being near resistance. Strong-looking breakout \
candles did not do better, so do not use candle patterns as a reason to buy or skip.
- Options on NIFTY only: Bank Nifty is shown for context, but the code rejects Bank Nifty option buys \
(they lost money in the 60-day backtest).
- Buy at the money or 1-2 strikes out (they move with the index); far out-of-the-money strikes rarely \
pay. The code never buys an expiry 0-1 days away, because time decay is fastest there.
- Avoid buying options just before a scheduled event (RBI policy, the budget, big results): \
implied volatility drops after the news and can wipe out a correct call.
- Stocks: news-backed breakouts with volume, or pullbacks that hold in a strong trend.
- No daily limit on the number of trades: take every setup with a real edge, but none after 2 losing \
trades in a day. About 90% of Indian option buyers lose money, so skip any setup that is not clean.
Rules: do not chase an opening gap; one trade may use at most 50% of the account; at most 3 \
positions. Do not double the same bet (for example a Nifty call plus a Bank Nifty call, or a call \
plus a bank stock on the same index move); a second position should be an independent idea, such \
as a stock with its own news. When you already hold the Nifty option and a slot and cash are free, \
actively look for one such stock trade (own news or results, volume, a sector that does not just \
track Nifty or the banks) and take it if it is clean; keep its risk within the stock risk rules. Flat, choppy days bleed option premium: the right answer is often no trade. Before every \
buy, check dated news with web search from sources such as """ + SOURCES + """, and make sure the \
reward clearly beats the risk and the costs. Sell only when the idea is clearly broken; stops, \
targets and invalidation levels already protect you, so do not sell on noise. Keep reasons to one \
or two sentences. Never invent prices: use the numbers given."""


@dataclass
class State:
    cash: float = START_CAPITAL
    start_capital: float = START_CAPITAL
    stocks: dict = field(default_factory=dict)        # symbol -> stock position (agent format)
    options: dict = field(default_factory=dict)       # id -> option position (options_bot format)
    trades: list = field(default_factory=list)        # closed trades, each with "type": stock|option
    day: str = ""
    day_start_equity: float = START_CAPITAL
    calls: dict = field(default_factory=lambda: {"big": 0, "small": 0})
    last_big: str = ""
    last_trigger: str = ""                            # setup seen at the last research call
    api_usd: dict = field(default_factory=dict)       # day -> estimated Claude API cost in US$
    last_check: str = ""
    prices: dict = field(default_factory=dict)        # stock symbol -> last price
    marks: dict = field(default_factory=dict)         # option id -> last premium
    halted: str = ""
    seq: int = 0
    log: list = field(default_factory=list)
    views: list = field(default_factory=list)         # today's research notes ("HH:MM view"), for the evening review
    lessons: list = field(default_factory=list)       # the bot's own rules of thumb from past days (evening review)
    reflections: dict = field(default_factory=dict)   # day -> what the evening review concluded

    def equity(self) -> float:
        st = self.cash + sum(p["qty"] * self.prices.get(s, p["entry"]) - p.get("loan", 0.0) for s, p in self.stocks.items())
        return st + sum(p["qty"] * self.marks.get(i, p["entry"]) for i, p in self.options.items())


def load_state(path: Path) -> State:
    return State(**json.loads(path.read_text())) if path.exists() else State()


def save_state(st: State, path: Path):
    st.log = st.log[-300:]
    path.write_text(json.dumps(asdict(st), indent=1, default=str))


# ---- views of the shared account in each sub-bot's own format (positions shared by reference) ----
def _a(st: State) -> A.State:
    return A.State(cash=st.cash, start_capital=st.start_capital, positions=st.stocks,
                   trades=[t for t in st.trades if t.get("type") == "stock"], day=st.day,
                   day_start_equity=st.day_start_equity, last_prices=st.prices, log=st.log)


def _o(st: State) -> O.State:
    return O.State(cash=st.cash, start_capital=st.start_capital, positions=st.options,
                   trades=[t for t in st.trades if t.get("type") == "option"], day=st.day,
                   last_check=st.last_check, marks=st.marks, seq=st.seq)


def _back(st: State, sub, kind: str, n_before: int):
    st.cash = round(sub.cash, 2)
    for t in sub.trades[n_before:]:
        t["type"] = kind
        st.trades.append(t)
    if kind == "option":
        st.seq = sub.seq


def tick(st: State, stock_bars: dict, stock_daily: dict, idx_bars: dict, idx_daily: dict, vix: float,
         now: datetime, client=None, quotes=None) -> dict:
    rep = {"time": now.isoformat(timespec="minutes"), "opened": [], "closed": [], "rejected": [], "view": "",
           "asked": None, "candidates": [], "prices": "estimate"}
    if now.weekday() >= 5 or not (A.OPEN <= now.time() <= A.CLOSE):
        rep["skipped"] = "market closed"
        return rep
    today = now.date().isoformat()
    if st.day != today:
        st.day, st.day_start_equity, st.calls, st.views = today, st.equity(), {"big": 0, "small": 0}, []
    for s, df in stock_bars.items():
        if not df.empty:
            st.prices[s] = float(df["close"].iloc[-1])

    # 1. rules-based exits
    a = _a(st); n = len(a.trades)
    closed = A.manage_exits(a, stock_bars, now)
    _back(st, a, "stock", n)
    o = _o(st); n = len(o.trades)
    closed += O.manage_exits(o, idx_bars, vix, now, quotes)
    _back(st, o, "option", n)
    for t in closed:
        t["type"] = t.get("type") or ("option" if "underlying" in t else "stock")
    rep["closed"] = closed
    st.last_check = now.isoformat(timespec="minutes")

    eq = st.equity()
    if eq <= st.start_capital * HALT_EQUITY_PCT and not st.halted:
        st.halted = f"equity Rs {eq:,.0f} hit the 20% drawdown halt"
    if st.halted or eq < st.day_start_equity * (1 - DAILY_LOSS_PCT):
        rep["skipped"] = st.halted or "daily loss limit hit: no new trades today"
        return rep

    # 2. scans
    snap = O.snapshot(idx_bars, idx_daily, vix, now, quotes)
    rep["prices"] = "kite" if snap["option_prices"].startswith("real") else "estimate"
    budget = max(min(st.cash, MAX_TRADE_PCT * eq) - 25, 0)
    for u in O.UNDERLYINGS:
        if u in snap:
            snap[u]["max_affordable_premium"] = round(budget / 1.012 / O.UNDERLYINGS[u]["lot"], 1)
    nb = stock_daily.get("NIFTYBEES")
    market_up = bool(nb is not None and len(nb) >= 200 and nb["close"].iloc[-1] > nb["close"].iloc[-200:].mean())
    cands = A.scan(stock_bars, stock_daily, now, set(st.stocks))
    rep["candidates"] = [c["symbol"] for c in cands]

    held = [{"type": "stock", "symbol": s, "qty": p["qty"], "entry": p["entry"], "last": st.prices.get(s),
             "stop": p["stop"], "target": p["target"], "horizon": p["horizon"], "opened": p["opened"],
             "deadline": p["deadline"]} for s, p in st.stocks.items()]
    held += [{"type": "option", "id": i, "option": O.name(p), "qty": p["qty"], "entry": p["entry"],
              "now": st.marks.get(i), "stop": p["stop"], "target": p["target"],
              "invalidation": p.get("invalidation", 0), "deadline": p["deadline"], "reason": p["reason"]}
             for i, p in st.options.items()]
    n_open = len(st.stocks) + len(st.options)
    entries_today = sum(1 for t in st.trades if t["opened"][:10] == today) + \
        sum(1 for p in list(st.stocks.values()) + list(st.options.values()) if p["opened"][:10] == today)
    losses_today = sum(1 for t in st.trades if t["closed"][:10] == today and t["net"] < 0)
    entries_ok = (now.time() < A.LAST_ENTRY and n_open < MAX_POSITIONS and entries_today < MAX_ENTRIES_PER_DAY
                  and losses_today < MAX_LOSSES_PER_DAY)
    if entries_today >= MAX_ENTRIES_PER_DAY or losses_today >= MAX_LOSSES_PER_DAY:
        rep["skipped"] = (f"{losses_today} losing trades today: no new trades" if losses_today >= MAX_LOSSES_PER_DAY
                          else f"{entries_today} trades already today: no new trades")
    recent_big = bool(st.last_big) and st.last_big[:10] == today and now - datetime.fromisoformat(st.last_big) < BIG_GAP_HOLDING
    trigger = setup_trigger(snap, cands)
    idle_wait = (not held and bool(st.last_big) and st.last_big[:10] == today and trigger == st.last_trigger
                 and now - datetime.fromisoformat(st.last_big) < BIG_GAP_IDLE)
    if idle_wait and not rep.get("skipped"):
        rep["skipped"] = "no new setup since the last research call"
    if entries_ok and st.calls["big"] < big_calls_allowed(now) and not (held and recent_big) and not idle_wait:
        model, search, kind = BIG_MODEL, True, "big"
        if not held and "range" not in trigger:
            model = SCOUT_MODEL          # routine look: Sonnet; Opus decides any buy and any breakout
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
    recent = [{"what": t.get("symbol") or O.name(t), "type": t["type"], "net": t["net"],
               "why": t.get("reason") or t.get("exit_reason")} for t in st.trades[-8:]]
    prompt = (f"Time: {now:%a %Y-%m-%d %H:%M} IST. New buys allowed until {A.LAST_ENTRY:%H:%M}.\n"
              f"Account: equity Rs {eq:,.0f}, cash Rs {st.cash:,.0f}, goal Rs 1,00,000. Free slots "
              f"{MAX_POSITIONS - n_open}. One trade may use up to Rs {budget:,.0f}. Research calls left today: "
              f"{MAX_BIG_CALLS - st.calls['big']} ({LATE_RESERVE} kept for after 13:00).\n"
              f"Market mood: NIFTYBEES {'above' if market_up else 'below'} its 200-day average"
              f"{'' if market_up else ' (stock risk per trade is halved)'}.\n"
              f"Index and options (premiums per unit; multiply by lot size; option_prices says if real):\n{json.dumps(snap)}\n"
              f"Stocks flagged by the scanner (5-minute data): {json.dumps(cands) if cands else 'none'}\n"
              f"Holdings: {json.dumps(held) if held else 'none'}\n"
              f"Recent closed trades: {json.dumps(recent) if recent else 'none'}\n"
              f"Stock setup track record: {json.dumps(A.scorecard(_a(st).trades)) if _a(st).trades else 'none yet'}\n"
              + (f"Lessons from your own past days (follow them unless today's facts clearly differ):\n- "
                 + "\n- ".join(st.lessons) + "\n" if st.lessons else "")
              + ("" if kind == "big" else "Quick watch only: describe the holdings; you cannot buy or sell now."))
    if kind == "big":
        from .feeds import digest
        if (d := digest()):
            prompt += "\n\n" + d
    st.calls[kind] += 1
    if kind == "big":
        st.last_big = now.isoformat(timespec="minutes")
        st.last_trigger = trigger
    try:
        plan, usage = ask(client, model, prompt, search)
    except Exception as e:
        log.error("smart_bot: Claude call failed: %s", e)
        rep["skipped"] = f"Claude call failed ({type(e).__name__}); no changes"
        return rep
    if model == SCOUT_MODEL and (plan.option_buys or plan.stock_buys):
        idea = "; ".join([f"{b.underlying} {b.kind}: {b.reason}" for b in plan.option_buys]
                         + [f"{b.symbol}: {b.reason}" for b in plan.stock_buys])
        first = usage
        st.calls["big"] += 1
        try:
            plan, usage = ask(client, BIG_MODEL, prompt + "\n\nA first-pass review proposed: " + idea +
                              "\nCheck it yourself and decide; no trade is fine.", search)
        except Exception as e:
            log.error("smart_bot: Opus check failed: %s", e)
            rep["skipped"] = f"Opus check failed ({type(e).__name__}); no buy"
            return rep
        usage["usd"] = round(usage.get("usd", 0.0) + first.get("usd", 0.0), 4)
        usage["scout"] = idea
        usage["sources"] = first.get("sources", []) + [u for u in usage.get("sources", []) if u not in first.get("sources", [])]
    used = [model] + ([BIG_MODEL] if usage.get("scout") else [])
    for m in used:
        k = "opus" if "opus" in m else "sonnet" if "sonnet" in m else "haiku"
        st.calls[k] = st.calls.get(k, 0) + 1
    rep["asked"], rep["view"] = usage, plan.view
    if plan.view and kind == "big":
        st.views = (st.views + [f"{now:%H:%M} {plan.view[:500]}"])[-20:]
    st.api_usd = {k: v for k, v in st.api_usd.items() if k >= (now.date() - timedelta(days=40)).isoformat()}
    st.api_usd[today] = round(st.api_usd.get(today, 0.0) + usage.get("usd", 0.0), 4)
    if kind == "small":
        if plan.stock_sells or plan.option_exits:
            rep["rejected"].append(("watch", "quick check wanted to sell; kept, rules decide"))
        return rep

    # 3. research call's sells
    for x in plan.stock_sells:
        if x.symbol in st.stocks:
            a = _a(st); n = len(a.trades)
            rep["closed"].append(A.close_pos(a, x.symbol, st.prices.get(x.symbol, st.stocks[x.symbol]["entry"]), now,
                                             f"claude: {x.reason}"))
            _back(st, a, "stock", n)
    for x in plan.option_exits:
        if x.id in st.options:
            o = _o(st); n = len(o.trades)
            rep["closed"].append(O.close_pos(o, x.id, st.marks.get(x.id, st.options[x.id]["entry"]), now, f"claude: {x.reason}"))
            _back(st, o, "option", n)

    # 4. buys, options first then stocks, sharing cash and the 3-position cap
    slots = MAX_POSITIONS - len(st.stocks) - len(st.options)
    eq = st.equity()
    if plan.option_buys:
        o = _o(st)
        exits, buys, rej = O.enforce(O.OptPlan(buys=plan.option_buys), o, snap, now, quotes, equity=eq)
        rep["rejected"] += rej
        for b, strike, exp, qty, fill in buys:
            if slots <= 0:
                rep["rejected"].append((f"{b.underlying} {b.kind}", f"max {MAX_POSITIONS} positions")); continue
            p = O.open_pos(o, b, strike, exp, qty, fill, now)
            if (rng := O.breakout_range(snap.get(b.underlying, {}), b.kind, now)):
                p["or_range"] = rng       # exit if the breakout fails back into the range
            p["sources"] = usage.get("sources", [])[:8]
            p["type"] = "option"
            rep["opened"].append(p)
            slots -= 1
        _back(st, o, "option", len(o.trades))
    if plan.stock_buys and slots > 0:
        a = _a(st)
        a.cash = min(st.cash, MAX_TRADE_PCT * eq)       # margin per trade capped at MAX_TRADE_PCT of equity
        spare = st.cash - a.cash
        prices = {c["symbol"]: c["last"] for c in cands} | {s: st.prices.get(s) for s in st.stocks}
        sells, buys, rej = A.enforce(A.AgentPlan(buys=plan.stock_buys), a, {k: v for k, v in prices.items() if v},
                                     now, market_up, equity=eq)
        rep["rejected"] += rej
        for k, (b, qty, entry) in enumerate(buys):
            if slots <= 0 or k > 0:              # one stock buy per tick, sized on its own MAX_TRADE_PCT
                rep["rejected"].append((b.symbol, f"max {MAX_POSITIONS} positions" if slots <= 0 else "one stock buy per check")); continue
            A.open_pos(a, b, qty, entry, now)
            rep["opened"].append({"type": "stock", "symbol": b.symbol, "qty": qty, "entry": round(entry, 2),
                                  "horizon": b.horizon, "setup": b.setup, "stop": b.stop, "target": b.target,
                                  "reason": b.reason, "sources": usage.get("sources", [])[:8]})
            slots -= 1
        st.cash = round(a.cash + spare, 2)
    elif plan.stock_buys:
        rep["rejected"] += [(b.symbol, f"max {MAX_POSITIONS} positions") for b in plan.stock_buys]
    if rep["rejected"] and st.views and st.views[-1].startswith(f"{now:%H:%M}"):
        # the evening review must see why a planned buy was not placed (the code's rules refused it)
        st.views[-1] = (st.views[-1] + " [CODE REFUSED: " + "; ".join(f"{s}: {w}" for s, w in rep["rejected"]) + "]")[:1200]
    return rep


def ask(client, model: str, prompt: str, search: bool) -> tuple[Plan, dict]:
    usage = {"model": model, "sources": [], "search_errors": [], "usd": 0.0}
    kw = dict(model=model, max_tokens=8000, system=SYSTEM)
    notes = ""
    if search:
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": int(os.environ.get("SEARCH_MAX_USES", "10"))}]
        msgs = [{"role": "user", "content": prompt}]
        r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
        for _ in range(4):
            usage["usd"] += cost_usd(model, getattr(r, "usage", None))
            usage["sources"] += [u for u in search_urls(r) if u not in usage["sources"]]
            usage["search_errors"] += search_errors(r)
            if r.stop_reason != "pause_turn":
                break
            msgs = msgs + [{"role": "assistant", "content": r.content}]
            r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
        else:
            usage["usd"] += cost_usd(model, getattr(r, "usage", None))
        notes = "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    content = prompt + (f"\n\nYour research:\n{notes}\n\nNow give the final decisions." if notes else "")
    parsed = client.messages.parse(output_format=Plan, messages=[{"role": "user", "content": content}], **kw)
    usage["usd"] = round(usage["usd"] + cost_usd(model, getattr(parsed, "usage", None)), 4)
    if parsed.parsed_output is None:
        raise RuntimeError("no usable plan")
    return parsed.parsed_output, usage


# ---------------- evening review: learn from the day ----------------
MAX_LESSONS = 12


class Reflection(BaseModel):
    lessons: list[str] = Field(description=f"the FULL updated list of at most {MAX_LESSONS} short, specific rules of "
                               "thumb (keep good old ones, merge duplicates, drop ones today's evidence contradicts)")
    review: str = Field(description="3-5 sentences: what went right or wrong today and why, and what to do differently")


REFLECT_SYSTEM = """You are the head trader reviewing your own paper trading day on NSE (Nifty options and \
stocks). Be honest and specific. Learn like a professional: separate bad luck (a sound setup that simply \
failed) from bad decisions (chasing, ignoring a rule, trading a quiet range day, holding against the \
evidence). One day is a small sample, so only add or change a lesson when the evidence is clear, and \
never write a lesson that contradicts the code's hard limits. Lessons must be concrete and checkable \
(a level, a time, a condition), not slogans. A note ending in [CODE REFUSED: ...] means the code's hard \
rules blocked that buy (for example the 20-day trend filter): that is the system working, not a missed \
order, so never write a lesson telling yourself to place such a trade."""


def reflect(st: State, client=None, now: datetime | None = None, after_exit: list | None = None) -> str | None:
    """Once per day after the close: review today's trades and research notes, update st.lessons."""
    now = now or datetime.now()
    today = now.date().isoformat()
    if st.reflections.get(today) or st.day != today:
        return None
    trades = [{k: t.get(k) for k in ("type", "symbol", "underlying", "kind", "strike", "entry", "exit", "net",
                                      "opened", "closed", "reason", "exit_reason", "invalidation")}
              for t in st.trades if t["closed"][:10] == today or t["opened"][:10] == today]
    if not trades and not st.views:
        return None
    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        import anthropic
        client = anthropic.Anthropic()
    hist = [{"day": t["closed"][:10], "what": t.get("symbol") or O.name(t), "net": t["net"],
             "why_out": t.get("exit_reason") or ""} for t in st.trades[-25:]]
    prompt = (f"Day: {today}. Equity Rs {st.equity():,.0f} (day start Rs {st.day_start_equity:,.0f}, "
              f"account start Rs {st.start_capital:,.0f}).\n"
              f"Today's trades: {json.dumps(trades, default=str)}\n"
              f"Today's research notes (every 15-30 min): {json.dumps(st.views)}\n"
              f"Recent trade history: {json.dumps(hist)}\n"
              + (f"What today's closed options did AFTER the exit (real quotes; judge the exit rule on many days, "
                 f"not one): {json.dumps(after_exit)}\n" if after_exit else "") +
              f"Current lessons: {json.dumps(st.lessons)}\n"
              "Review the day and return the updated lessons.")
    r = client.messages.parse(model=BIG_MODEL, max_tokens=6000, system=REFLECT_SYSTEM, thinking={"type": "adaptive"},
                              output_format=Reflection, messages=[{"role": "user", "content": prompt}])
    out = r.parsed_output
    if out is None:
        return None
    st.lessons = [x.strip()[:300] for x in out.lessons if x.strip()][:MAX_LESSONS]
    st.reflections = {k: v for k, v in st.reflections.items() if k >= (now.date() - timedelta(days=60)).isoformat()}
    st.reflections[today] = out.review[:1500]
    st.api_usd[today] = round(st.api_usd.get(today, 0.0) + cost_usd(BIG_MODEL, getattr(r, "usage", None)), 4)
    return out.review
