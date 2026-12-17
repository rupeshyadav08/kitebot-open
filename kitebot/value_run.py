"""Evening run of value_bot: `python -m kitebot value-run`. PAPER ONLY."""
from __future__ import annotations

import json

from . import value_bot as V
from .markets import now_ist
from .notify import esc, send
from .universe import load_universe


def closes_yf(symbols: list[str]) -> dict[str, float]:
    import yfinance as yf
    df = yf.download([f"{s}.NS" for s in symbols], period="5d", interval="1d", progress=False, auto_adjust=False)
    out = {}
    close = df["Close"] if "Close" in df else df
    for s in symbols:
        try:
            v = close[f"{s}.NS"].dropna()
            if len(v):
                out[s] = round(float(v.iloc[-1]), 2)
        except KeyError:
            pass
    return out


def rs(x: float, sign=False) -> str:
    return ("+" if sign and x >= 0 else "-" if x < 0 else "") + f"₹{abs(x):,.0f}"


def message(rep: dict, st: V.State) -> str | None:
    if not (rep["bought"] or rep["sold"] or rep["reviewed"]):
        return None
    lines = [f"📚 <b>value_bot weekly review</b> (paper, long-term) · {rep['date']}"]
    for b in rep["bought"]:
        lines.append(f"🟢 Bought {b['qty']} {b['symbol']} @ ₹{b['price']:,.2f} · {esc(b.get('thesis', '')[:160])}")
    for t in rep["sold"]:
        lines.append(f"{'✅' if t['net'] > 0 else '🔴'} Sold {t['symbol']} @ ₹{t['exit']:,.2f} ({t['return_pct']:+.1f}%, "
                     f"net {rs(t['net'], True)}) · {esc(t['reason'][:120])}")
    if rep["reviewed"] and not rep["bought"] and not rep["sold"]:
        lines.append("No changes this week.")
    eq = st.equity()
    lines.append(f"Holdings {len(st.positions)}, equity {rs(eq)} ({rs(eq - st.start_capital, True)} since ₹{st.start_capital:,.0f} start)")
    if rep.get("view"):
        lines.append(f"🤖 {esc(rep['view'][:500])}")
    return "\n".join(lines)


def run(settings, client=None, closes_fn=closes_yf, funds_ticker=None) -> dict:
    now = now_ist()
    path = settings.state_dir / "value.json"
    st = V.load_state(path)
    syms, _ = load_universe(settings)
    closes = closes_fn(sorted(set(syms) | set(st.positions)))
    rep = V.run_once(st, syms, closes, now.date(),
                     lambda: V.fetch_fundamentals(syms, settings.data_dir, now.date(), funds_ticker), client=client)
    V.save_state(st, path)
    eq = st.equity()
    print(f"# {V.NAME} (Graham-style long-term value investor, paper)")
    print(f"[{V.NAME}] equity Rs {eq:,.2f} ({eq / st.start_capital * 100 - 100:+.2f}% since Rs {st.start_capital:,.0f} start), "
          f"cash Rs {st.cash:,.2f}, {len(st.positions)} holdings"
          + (f", weekly review done" if rep["reviewed"] else "") + (f", skipped: {rep['skipped']}" if rep.get("skipped") else ""))
    if rep.get("candidates"):
        print(f"  passed the Graham screen: {', '.join(rep['candidates'])}")
    for b in rep["bought"]:
        print(f"  BUY {b['qty']} {b['symbol']} @ {b['price']}: {b.get('thesis', '')}")
    for t in rep["sold"]:
        print(f"  SELL {t['symbol']} @ {t['exit']} net {t['net']:+.2f} ({t['reason']})")
    for s, why in rep["rejected"]:
        print(f"  rejected {s}: {why}")
    for s, p in st.positions.items():
        now_px = st.marks.get(s, p["entry"])
        print(f"  holding {p['qty']} {s}: bought {p['entry']}, now {now_px} ({(now_px / p['entry'] - 1) * 100:+.1f}%)")
    if rep.get("view"):
        print("  view:", rep["view"])
    asked = rep.get("asked") or {}
    if asked.get("search_errors"):
        print(f"  web search errors: {asked['search_errors']}")
    for u in asked.get("sources", [])[:8]:
        print(f"  source: {u['title']} {u['url']}")
    msg = message(rep, st)
    if msg:
        send(msg)
    with open(settings.reports_dir / "value_trades.json", "w") as f:
        json.dump({"equity": round(eq, 2), "holdings": st.positions, "trades": st.trades}, f, indent=1)
    return rep
