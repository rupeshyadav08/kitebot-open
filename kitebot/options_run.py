"""Runs one options_bot tick with live index data: `python -m kitebot options-tick`. PAPER ONLY."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import options_bot as O
from .data import _clean
from .markets import now_ist
from .notify import esc, send


def download(cache_dir: Path, today: str):
    import yfinance as yf
    tickers = [u["ticker"] for u in O.UNDERLYINGS.values()] + [O.VIX_TICKER]

    def split(df):
        out = {}
        for und, u in list(O.UNDERLYINGS.items()) + [("VIX", {"ticker": O.VIX_TICKER})]:
            try:
                sub = _clean(df[u["ticker"]].dropna(how="all"))
                if not sub.empty:
                    out[und] = sub
            except KeyError:
                pass
        return out
    bars = split(yf.download(tickers, period="5d", interval="5m", group_by="ticker", progress=False, auto_adjust=False))
    daily = split(yf.download(tickers, period="3mo", interval="1d", group_by="ticker", progress=False, auto_adjust=False))
    vix_df = bars.get("VIX") if bars.get("VIX") is not None else daily.get("VIX")
    vix = float(vix_df["close"].iloc[-1]) if vix_df is not None and not vix_df.empty else 14.0
    return bars, daily, vix


def rs(x: float, sign=False) -> str:
    return ("+" if sign and x >= 0 else "-" if x < 0 else "") + f"₹{abs(x):,.0f}"


def message(rep: dict, st: O.State, end_of_day: bool) -> str | None:
    lines = []
    for p in rep["opened"]:
        lines.append(f"🟢 Bought {p['lots']} lot ({p['qty']}) {O.name(p)} @ ₹{p['entry']:,.2f} = {rs(p['qty'] * p['entry'])}\n"
                     f"   stop ₹{p['stop']:,.2f}, target ₹{p['target']:,.2f} · {esc(p['reason'][:200])}")
        links = [f'<a href="{esc(u["url"])}">{esc(u["title"][:40] or "link")}</a>' for u in p.get("sources", [])[:3]]
        if links:
            lines.append("   📰 " + " · ".join(links))
    for t in rep["closed"]:
        lines.append(f"{'✅' if t['net'] > 0 else '🔴'} Sold {O.name(t)} @ ₹{t['exit']:,.2f} ({t['return_pct']:+.0f}%, "
                     f"{esc(t['exit_reason'][:60])}): net {rs(t['net'], True)}")
    if not lines and not end_of_day:
        return None
    head = f"🎲 <b>options_bot</b> (paper, high risk) · {rep['time'][11:16]} IST"
    if end_of_day:
        today = [t for t in st.trades if t["closed"][:10] == st.day]
        head = f"🎲 <b>options_bot day summary</b> (paper) · {st.day}"
        lines.append(f"Trades closed today: {len(today)}, net {rs(sum(t['net'] for t in today), True)}")
        for i, p in st.positions.items():
            lines.append(f"Holding {O.name(p)}: bought ₹{p['entry']:,.2f}, now about ₹{st.marks.get(i, p['entry']):,.2f}")
    eq = st.equity()
    lines.append(f"Equity {rs(eq)} ({rs(eq - st.start_capital, True)} since ₹{st.start_capital:,.0f} start · goal ₹{O.TARGET:,.0f})")
    if st.status:
        lines.append(f"Experiment over: {st.status}")
    if rep.get("view"):
        lines.append(f"🤖 {esc(rep['view'][:400])}")
    lines.append("<i>Option prices are real Kite quotes.</i>" if rep.get("prices") == "kite"
                 else "<i>Option prices are estimates from the index and India VIX (Kite not connected today).</i>")
    return head + "\n" + "\n".join(lines)


def run(settings, now: datetime | None = None, client=None, fetch=download, quotes="auto") -> dict:
    now = now or now_ist()
    path = settings.state_dir / "options.json"
    st = O.load_state(path)
    if now.weekday() >= 5 or not (O.OPEN <= now.time() <= O.CLOSE.replace(minute=45)):
        print(f"[{O.NAME}] market closed at {now:%a %H:%M}; nothing to do")
        return {"skipped": "market closed"}
    bars, daily, vix = fetch(settings.data_dir, now.date().isoformat())
    if quotes == "auto":
        from .kite_quotes import connect
        quotes = connect(settings, now.date())
    rep = O.tick(st, bars, daily, vix, min(now, datetime.combine(now.date(), O.CLOSE)), client=client, quotes=quotes)
    O.save_state(st, path)
    marker = settings.state_dir / f"options_eod_{now.date().isoformat()}"
    end_of_day = now.time() >= O.EXPIRY_EXIT.replace(minute=25) and not marker.exists()
    if end_of_day:
        for old in settings.state_dir.glob("options_eod_*"):
            old.unlink()
        marker.touch()
    print(f"[{O.NAME}] {rep['time']} prices {rep.get('prices', '?')} VIX {vix:.2f} equity Rs {st.equity():,.2f} cash Rs {st.cash:,.2f} "
          f"open {[O.name(p) for p in st.positions.values()]} {('skipped: ' + rep['skipped']) if rep.get('skipped') else ''}")
    for p in rep["opened"]:
        print(f"  BUY {p['qty']} {O.name(p)} @ {p['entry']} stop {p['stop']} target {p['target']}: {p['reason']}")
    for t in rep["closed"]:
        print(f"  SELL {O.name(t)} @ {t['exit']} net {t['net']:+.2f} ({t['exit_reason']})")
    for s, why in rep["rejected"]:
        print(f"  rejected {s}: {why}")
    if rep.get("view"):
        print("  view:", rep["view"])
    asked = rep.get("asked") or {}
    if asked.get("search_errors"):
        print(f"  web search errors: {asked['search_errors']} ({len(asked.get('sources', []))} pages still found)")
    for u in (rep.get("asked") or {}).get("sources", [])[:8]:
        print(f"  source: {u['title']} {u['url']}")
    msg = message(rep, st, end_of_day)
    if msg:
        send(msg)
    with open(settings.reports_dir / "options_trades.json", "w") as f:
        json.dump({"equity": round(st.equity(), 2), "status": st.status, "trades": st.trades}, f, indent=1)
    return rep


def summary(settings) -> None:
    """Printed after the evening run so the options experiment shows in the daily log and README."""
    path = settings.state_dir / "options.json"
    if not path.exists():
        return
    st = O.load_state(path)
    eq = st.equity()
    print(f"# {O.NAME} (high-risk options, paper, estimated prices)")
    print(f"[{O.NAME}] equity Rs {eq:,.2f} ({eq / st.start_capital * 100 - 100:+.1f}% since Rs {st.start_capital:,.0f} start, "
          f"goal Rs {O.TARGET:,.0f}){' · ' + st.status if st.status else ''}")
    today = [t for t in st.trades if t["closed"][:10] == st.day]
    for t in today:
        print(f"  {O.name(t)}: bought {t['entry']} sold {t['exit']} ({t['return_pct']:+.0f}%, {t['exit_reason'][:60]}) net Rs {t['net']:+.2f}")
    for i, p in st.positions.items():
        print(f"  holding {O.name(p)} x{p['qty']}: bought {p['entry']}, now about {st.marks.get(i, p['entry'])}")
    if st.trades:
        wins = sum(t["net"] > 0 for t in st.trades)
        print(f"  all trades: {len(st.trades)}, {wins} winners, net Rs {sum(t['net'] for t in st.trades):+.2f}")


def check(settings) -> None:
    """Download the data and print the market snapshot Claude would see (no Claude call, no trades)."""
    now = now_ist()
    bars, daily, vix = download(settings.data_dir, now.date().isoformat())
    for k, df in bars.items():
        print(f"[{O.NAME}] {k}: {len(df)} 5-min bars, last {df.index[-1]} close {df['close'].iloc[-1]:.2f}")
    print(json.dumps(O.snapshot(bars, daily, vix, now), indent=1))
