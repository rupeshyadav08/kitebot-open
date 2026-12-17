"""Runs one smart_agent tick with live data: `python -m kitebot agent-tick`.

Downloads today's 5-minute bars for the Nifty 100 in one batched Yahoo request (free,
may be a few minutes delayed) and daily bars once a day (cached), runs agent.tick(),
saves state/agent.json, writes reports/agent_log.md and sends Telegram messages for trades
and an end-of-day summary.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from . import agent as A
from .data import _clean
from .markets import now_ist
from .notify import esc, send


def _split(df: pd.DataFrame, symbols: list[str]) -> dict[str, pd.DataFrame]:
    out = {}
    if df is None or df.empty:
        return out
    for s in symbols:
        t = f"{s}.NS"
        try:
            sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
            sub = _clean(sub.dropna(how="all"))
            if not sub.empty:
                out[s] = sub
        except KeyError:
            continue
    return out


def download(symbols: list[str], cache_dir: Path, today: str):
    import yfinance as yf
    tickers = [f"{s}.NS" for s in symbols]
    intraday = _split(yf.download(tickers, period="5d", interval="5m", group_by="ticker", progress=False,
                                  auto_adjust=False, threads=True), symbols)
    cache = cache_dir / f"agent_daily_{today}.pkl"
    if cache.exists():
        daily = pd.read_pickle(cache)
    else:
        daily = _split(yf.download(tickers, period="1y", interval="1d", group_by="ticker", progress=False,
                                   auto_adjust=False, threads=True), symbols)
        for old in cache_dir.glob("agent_daily_*.pkl"):
            old.unlink()
        pd.to_pickle(daily, cache)
    return intraday, daily


def _fmt_trade(t: dict) -> str:
    icon = "✅" if t["net"] > 0 else "🔴"
    return (f"{icon} Sold {t['qty']} {t['symbol']} @ ₹{t['exit']:,.2f} ({t['horizon']}, {esc(t['setup'])}): "
            f"net {'+' if t['net'] >= 0 else '-'}₹{abs(t['net']):,.2f} · {esc(t['reason'][:80])}")


def message(rep: dict, st: A.State, end_of_day: bool) -> str | None:
    lines = []
    for o in rep["opened"]:
        lines.append(f"🟢 Bought {o['qty']} {o['symbol']} @ ₹{o['entry']:,.2f} · {o['horizon']}, {esc(o['setup'])} · "
                     f"stop ₹{o['stop']:,.2f}, target ₹{o['target']:,.2f}\n   {esc(o['reason'][:200])}")
        links = [f'<a href="{esc(u["url"])}">{esc(u["title"][:40] or "link")}</a>' for u in o.get("sources", [])[:3]]
        if links:
            lines.append("   📰 " + " · ".join(links))
    lines += [_fmt_trade(t) for t in rep["closed"]]
    if not lines and not end_of_day:
        return None
    eq = st.equity()
    head = f"⚡ <b>smart_agent</b> (paper) · {rep['time'][11:16]} IST"
    if end_of_day:
        today = [t for t in st.trades if t["closed"][:10] == st.day]
        net = sum(t["net"] for t in today)
        head = f"🌇 <b>smart_agent day summary</b> (paper) · {st.day}"
        lines.append(f"Trades closed today: {len(today)}, net {'+' if net >= 0 else '-'}₹{abs(net):,.2f}")
        for s, p in st.positions.items():
            lines.append(f"Holding {p['qty']} {s} ({p['horizon']}) bought ₹{p['entry']:,.2f}, now ₹{st.last_prices.get(s, p['entry']):,.2f}")
        lines.append(f"Claude calls today: {st.calls['big']} large, {st.calls['small']} small")
    tot = eq - st.start_capital
    lines.append(f"Equity ₹{eq:,.2f} ({'+' if tot >= 0 else '-'}₹{abs(tot):,.2f} since start)")
    if rep.get("view"):
        lines.append(f"🤖 {esc(rep['view'][:500])}")
    return head + "\n" + "\n".join(lines)


def run(settings, now: datetime | None = None, client=None, fetch=download) -> dict:
    from .universe import load_universe
    now = now or now_ist()
    path = settings.state_dir / "agent.json"
    st = A.load_state(path, settings.risk.starting_capital)
    if now.weekday() >= 5 or not (A.OPEN <= now.time() <= A.CLOSE.replace(minute=45)):
        print(f"[{A.NAME}] market closed at {now:%a %H:%M}; nothing to do")
        return {"skipped": "market closed"}
    syms, _ = load_universe(settings)
    bars, daily = fetch(syms + list(A.INDEX_ETFS), settings.data_dir, now.date().isoformat())
    rep = A.tick(st, bars, daily, min(now, datetime.combine(now.date(), A.CLOSE)), client=client)
    save_state(st, path)
    marker = settings.state_dir / f"agent_eod_{now.date().isoformat()}"
    end_of_day = now.time() >= A.SAME_DAY_EXIT.replace(minute=25) and not marker.exists()
    if end_of_day:
        for old in settings.state_dir.glob("agent_eod_*"):
            old.unlink()
        marker.touch()
    print(f"[{A.NAME}] {rep['time']} equity Rs {st.equity():.2f} open {list(st.positions)} "
          f"candidates {rep['candidates']} {('skipped: ' + rep['skipped']) if rep.get('skipped') else ''}")
    for o in rep["opened"]:
        print(f"  BUY {o['qty']} {o['symbol']} @ {o['entry']} [{o['horizon']}/{o['setup']}]: {o['reason']}")
    for t in rep["closed"]:
        print(f"  SELL {t['symbol']} net {t['net']:+.2f} ({t['reason']})")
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
    with open(settings.reports_dir / "agent_trades.json", "w") as f:
        json.dump({"trades": st.trades, "scorecard": A.scorecard(st.trades)}, f, indent=1)
    return rep


def save_state(st, path):
    A.save_state(st, path)
