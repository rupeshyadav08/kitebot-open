"""value_bot: a Benjamin Graham-style long-term investor. PAPER ONLY, never live.

Added 2026-11-05: next to the disciplined options bot, a patient value investor
with Rs 30,000 of virtual money that buys good Nifty 100 businesses at sensible prices and holds.

How it works:
  1. Every evening it marks holdings to the close (no Claude call).
  2. Once a week (first evening run of the week, or when it holds nothing) it downloads
     fundamentals for the Nifty 100 (Yahoo Finance) and runs a Graham screen, adapted for India:
       - profitable (EPS > 0), P/E 0-30, P/B under 5, P/E x P/B under 75
         (Graham's 22.5 suits 1970s US prices; Indian quality stocks rarely pass it)
       - return on equity at least 12%
       - debt/equity under 1 for non-financial companies
       - pays a dividend
     Each passing stock gets a Graham number, sqrt(22.5 x EPS x book value per share), and
     a margin of safety = Graham number / price - 1.
  3. Claude (with web search on Screener, Tickertape, filings and news) reviews the best 15
     candidates and the holdings and decides what to buy and what to sell, checking for red flags
     (governance, promoter pledges, one-off profits, falling sales).
Rules the code enforces: buy only stocks that passed this week's screen; at most 10 holdings;
each buy at most 15% of equity; keep at least 5% cash; delivery (CNC) charges; fills at the
evening close plus 0.1% slippage. There is no stop-loss: a value investor sells when the business
changes or the price runs far above value, not on price noise. Claude's sells need a reason; the
code also sells anything that becomes loss-making.
State lives in state/value.json.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from .charges import leg_charges
from .sources import SOURCES, search_errors, search_urls

log = logging.getLogger(__name__)

NAME = "value_bot"
START_CAPITAL = 30000.0
MAX_HOLDINGS = 10
MAX_BUY_PCT = 0.15
MIN_CASH_PCT = 0.05
SLIPPAGE = 0.001
MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
FINANCIAL = ("Financial Services", "Financial")

SCREEN = {"pe_max": 30.0, "pb_max": 5.0, "pe_pb_max": 75.0, "roe_min": 0.12, "de_max": 100.0}


# ---------------- fundamentals ----------------
def fetch_fundamentals(symbols: list[str], cache_dir: Path, today: date, ticker=None) -> dict[str, dict]:
    """{symbol: metrics} from Yahoo Finance, cached for the day in data/."""
    p = cache_dir / f"fundamentals_{today.isoformat()}.json"
    if p.exists():
        return json.loads(p.read_text())
    if ticker is None:
        import yfinance as yf
        ticker = lambda s: yf.Ticker(f"{s}.NS").info
    out = {}
    for s in symbols:
        try:
            i = ticker(s) or {}
        except Exception as e:
            log.warning("fundamentals %s: %s", s, type(e).__name__)
            continue
        out[s] = {k: i.get(k) for k in (
            "currentPrice", "trailingEps", "bookValue", "trailingPE", "priceToBook", "returnOnEquity",
            "debtToEquity", "dividendYield", "trailingAnnualDividendYield", "revenueGrowth", "earningsGrowth", "marketCap", "sector",
            "longName", "profitMargins", "fiftyTwoWeekHigh", "fiftyTwoWeekLow")}
    cache_dir.mkdir(parents=True, exist_ok=True)
    for old in cache_dir.glob("fundamentals_*.json"):
        old.unlink()
    p.write_text(json.dumps(out))
    return out


def dividend_yield(f: dict) -> float:
    """As a fraction. Yahoo's trailingAnnualDividendYield is a fraction; newer dividendYield is in percent."""
    t = f.get("trailingAnnualDividendYield")
    if t:
        return float(t)
    d = f.get("dividendYield")
    return float(d) / 100 if d else 0.0


def graham_number(eps: float, bvps: float) -> float:
    return math.sqrt(22.5 * eps * bvps) if eps and bvps and eps > 0 and bvps > 0 else 0.0


def screen(funds: dict[str, dict]) -> list[dict]:
    """Stocks that pass the Graham screen, best margin of safety first."""
    rows = []
    for s, f in funds.items():
        price, eps, bv = f.get("currentPrice"), f.get("trailingEps"), f.get("bookValue")
        if not price or not eps or eps <= 0 or not bv or bv <= 0:
            continue
        pe = f.get("trailingPE") or price / eps
        pb = f.get("priceToBook") or price / bv
        roe = f.get("returnOnEquity")
        de = f.get("debtToEquity")
        fin = (f.get("sector") or "") in FINANCIAL
        why = []
        if not (0 < pe <= SCREEN["pe_max"]): why.append("P/E")
        if pb > SCREEN["pb_max"]: why.append("P/B")
        if pe * pb > SCREEN["pe_pb_max"]: why.append("P/E x P/B")
        if roe is None or roe < SCREEN["roe_min"]: why.append("ROE")
        if not fin and de is not None and de > SCREEN["de_max"]: why.append("debt")
        dy = dividend_yield(f)
        if not dy: why.append("no dividend")
        if why:
            continue
        g = graham_number(eps, bv)
        rows.append({"symbol": s, "name": f.get("longName"), "sector": f.get("sector"), "price": round(price, 2),
                     "pe": round(pe, 1), "pb": round(pb, 2), "roe_pct": round(roe * 100, 1),
                     "debt_to_equity": None if de is None else round(de / 100, 2),
                     "dividend_yield_pct": round(dy * 100, 2),
                     "revenue_growth_pct": None if f.get("revenueGrowth") is None else round(f["revenueGrowth"] * 100, 1),
                     "earnings_growth_pct": None if f.get("earningsGrowth") is None else round(f["earningsGrowth"] * 100, 1),
                     "graham_number": round(g, 1), "margin_of_safety_pct": round((g / price - 1) * 100, 1)})
    rows.sort(key=lambda r: (-r["margin_of_safety_pct"], -r["roe_pct"]))
    return rows


# ---------------- Claude ----------------
class VBuy(BaseModel):
    symbol: str
    weight_pct: float = Field(description="share of total equity to put in this stock, 5-15")
    thesis: str = Field(description="one or two sentences: why it is a good business at a fair price")
    sell_if: str = Field(description="what would make you sell: a business change or a price far above value")


class VSell(BaseModel):
    symbol: str
    reason: str


class VPlan(BaseModel):
    sells: list[VSell] = Field(default_factory=list)
    buys: list[VBuy] = Field(default_factory=list)
    view: str = ""


SYSTEM = """You are a patient value investor in the tradition of Benjamin Graham and The Intelligent \
Investor, managing a PAPER portfolio of Indian large caps for years, not days. Buy good businesses \
(steady profits, high return on equity, low debt, honest management, dividends) only at a margin of \
safety to their value. Ignore daily price noise and market mood; Mr. Market's swings are an \
opportunity, not a signal. Before buying, check with web search for red flags: governance issues, \
SEBI or exchange actions, promoter pledging, related-party deals, one-off profits, falling sales, \
or big debt. Sources: """ + SOURCES + """. Prefer Screener and Tickertape for numbers, exchange \
filings for facts. Diversify across sectors (at most 3 stocks per sector). Sell only when the \
business has changed for the worse, a red flag appears, or the price is far above value (for \
example well above 1.5x the Graham number). Doing nothing is often right. Never invent numbers."""


def ask(client, prompt: str) -> tuple[VPlan, dict]:
    usage = {"model": MODEL, "sources": [], "search_errors": []}
    kw = dict(model=MODEL, max_tokens=8000, system=SYSTEM)
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": int(os.environ.get("SEARCH_MAX_USES", "10"))}]
    msgs = [{"role": "user", "content": prompt}]
    r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
    for _ in range(4):
        usage["sources"] += [u for u in search_urls(r) if u not in usage["sources"]]
        usage["search_errors"] += search_errors(r)
        if r.stop_reason != "pause_turn":
            break
        msgs = msgs + [{"role": "assistant", "content": r.content}]
        r = client.messages.create(thinking={"type": "adaptive"}, tools=tools, messages=msgs, **kw)
    notes = "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    content = prompt + (f"\n\nYour research:\n{notes}\n\nNow give the final decisions." if notes else "")
    parsed = client.messages.parse(output_format=VPlan, messages=[{"role": "user", "content": content}], **kw)
    if parsed.parsed_output is None:
        raise RuntimeError("no usable plan")
    return parsed.parsed_output, usage


# ---------------- state ----------------
@dataclass
class State:
    cash: float = START_CAPITAL
    start_capital: float = START_CAPITAL
    positions: dict = field(default_factory=dict)    # symbol -> {qty, entry, opened, thesis, sell_if, graham}
    trades: list = field(default_factory=list)
    marks: dict = field(default_factory=dict)        # symbol -> last close
    last_review: str = ""
    view: str = ""

    def equity(self) -> float:
        return self.cash + sum(p["qty"] * self.marks.get(s, p["entry"]) for s, p in self.positions.items())


def load_state(path: Path) -> State:
    return State(**json.loads(path.read_text())) if path.exists() else State()


def save_state(st: State, path: Path):
    path.write_text(json.dumps(asdict(st), indent=1, default=str))


def buy(st: State, sym: str, qty: int, price: float, when: str, thesis: str, sell_if: str, graham: float) -> dict:
    fill = round(price * (1 + SLIPPAGE), 2)
    ch = round(leg_charges(qty * fill, "BUY", "CNC").total, 2)
    st.cash = round(st.cash - qty * fill - ch, 2)
    if sym in st.positions:                          # add to an existing holding at the average price
        p = st.positions[sym]
        tot = p["qty"] + qty
        p["entry"] = round((p["entry"] * p["qty"] + fill * qty) / tot, 2)
        p["qty"], p["charges"] = tot, round(p["charges"] + ch, 2)
    else:
        st.positions[sym] = {"qty": qty, "entry": fill, "charges": ch, "opened": when, "thesis": thesis,
                             "sell_if": sell_if, "graham": graham}
    st.marks[sym] = price
    return {"symbol": sym, "qty": qty, "price": fill, "charges": ch}


def sell(st: State, sym: str, price: float, when: str, reason: str) -> dict:
    p = st.positions.pop(sym)
    st.marks.pop(sym, None)
    fill = round(price * (1 - SLIPPAGE), 2)
    ch = round(leg_charges(p["qty"] * fill, "SELL", "CNC").total, 2)
    st.cash = round(st.cash + p["qty"] * fill - ch, 2)
    net = round(p["qty"] * (fill - p["entry"]) - p["charges"] - ch, 2)
    t = {"symbol": sym, "qty": p["qty"], "entry": p["entry"], "exit": fill, "opened": p["opened"], "closed": when,
         "reason": reason, "net": net, "return_pct": round((fill / p["entry"] - 1) * 100, 1)}
    st.trades.append(t)
    return t


# ---------------- one evening run ----------------
def review_due(st: State, today: date) -> bool:
    if not st.last_review:
        return True
    last = date.fromisoformat(st.last_review[:10])
    return today.isocalendar()[:2] != last.isocalendar()[:2]


def run_once(st: State, symbols: list[str], closes: dict[str, float], today: date, funds_fn, client=None) -> dict:
    """closes: symbol -> today's close. funds_fn() -> fundamentals dict (called only on review days)."""
    rep = {"date": today.isoformat(), "bought": [], "sold": [], "rejected": [], "view": "", "reviewed": False, "asked": None}
    for s in st.positions:
        if s in closes:
            st.marks[s] = closes[s]
    if not review_due(st, today):
        return rep
    funds = funds_fn()
    # rule: sell anything that turned loss-making
    for s in list(st.positions):
        f = funds.get(s) or {}
        if f.get("trailingEps") is not None and f["trailingEps"] <= 0 and s in closes:
            rep["sold"].append(sell(st, s, closes[s], today.isoformat(), "company is now loss-making"))
    cands = [c for c in screen(funds) if c["symbol"] in closes]
    rep["candidates"] = [c["symbol"] for c in cands[:15]]
    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            rep["skipped"] = "no ANTHROPIC_API_KEY"
            return rep
        import anthropic
        client = anthropic.Anthropic()
    eq = st.equity()
    held = [{"symbol": s, "qty": p["qty"], "entry": p["entry"], "now": st.marks.get(s), "since": p["opened"],
             "thesis": p["thesis"], "sell_if": p["sell_if"], "graham_number_at_buy": p.get("graham"),
             "metrics_now": {k: (funds.get(s) or {}).get(k) for k in ("trailingPE", "priceToBook", "returnOnEquity",
                                                                     "debtToEquity", "earningsGrowth")}}
            for s, p in st.positions.items()]
    prompt = (f"Date: {today:%A %d %B %Y}. Weekly review of a long-term value portfolio (paper).\n"
              f"Equity Rs {eq:,.0f}, cash Rs {st.cash:,.0f}. Max {MAX_HOLDINGS} holdings, each buy 5-15% of equity.\n"
              f"Holdings: {json.dumps(held) if held else 'none yet'}\n"
              f"Stocks that passed this week's Graham screen (best margin of safety first):\n{json.dumps(cands[:15])}\n"
              "Research the most promising candidates and every holding, then decide. Buying nothing is fine.")
    try:
        plan, usage = ask(client, prompt)
    except Exception as e:
        log.error("value_bot: Claude call failed: %s", e)
        rep["skipped"] = f"Claude call failed ({type(e).__name__}); no changes"
        return rep
    st.last_review = datetime.combine(today, datetime.min.time()).isoformat(timespec="minutes")
    rep.update(reviewed=True, asked=usage, view=plan.view)
    st.view = plan.view
    for x in plan.sells:
        if x.symbol in st.positions and x.symbol in closes:
            rep["sold"].append(sell(st, x.symbol, closes[x.symbol], today.isoformat(), x.reason))
    ok = {c["symbol"]: c for c in cands}
    eq = st.equity()
    for b in plan.buys:
        s = b.symbol.upper().strip()
        if s not in ok:
            rep["rejected"].append((s, "did not pass this week's screen")); continue
        if s not in st.positions and len(st.positions) >= MAX_HOLDINGS:
            rep["rejected"].append((s, f"max {MAX_HOLDINGS} holdings")); continue
        have = st.positions.get(s, {}).get("qty", 0) * closes[s]
        want = min(max(b.weight_pct, 0), MAX_BUY_PCT * 100) / 100 * eq - have
        spend = min(want, st.cash - MIN_CASH_PCT * eq)
        qty = int(spend // (closes[s] * (1 + SLIPPAGE) * 1.002))
        if qty < 1:
            rep["rejected"].append((s, "not enough cash for one share within the limits")); continue
        r = buy(st, s, qty, closes[s], today.isoformat(), b.thesis, b.sell_if, ok[s]["graham_number"])
        r["thesis"] = b.thesis
        rep["bought"].append(r)
    return rep
