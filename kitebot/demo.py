"""One-off demo trade, kept apart from the real paper results (state/demo.json).

  python -m kitebot demo-buy --symbol ZYDUSLIFE   # buys about Rs 5,000 at the live price
  python -m kitebot demo-sell                     # sells at the latest price, reports profit

Virtual money only. A buy and sell on the same day is charged as intraday by Zerodha, so the
intraday (MIS) charge rates are used.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from .charges import leg_charges
from .markets import now_ist

BUDGET = 5000.0


def live_price(symbol: str) -> float:
    import yfinance as yf
    df = yf.Ticker(f"{symbol}.NS").history(period="1d", interval="1m")
    if df.empty:
        df = yf.Ticker(f"{symbol}.NS").history(period="5d")
    if df.empty:
        raise SystemExit(f"No price for {symbol}")
    return float(df["Close"].iloc[-1])


def _file(settings) -> Path:
    return settings.state_dir / "demo.json"


def buy(settings, symbol: str, price_fn=live_price):
    f = _file(settings)
    if f.exists() and json.loads(f.read_text()).get("status") == "open":
        raise SystemExit("A demo trade is already open; run demo-sell first.")
    px = price_fn(symbol)
    qty = math.floor(BUDGET / px)
    if qty < 1:
        raise SystemExit(f"{symbol} at Rs {px:.2f} is above the Rs {BUDGET:.0f} demo budget")
    ch = leg_charges(qty * px, "BUY", "MIS", symbol).total
    t = {"status": "open", "symbol": symbol, "qty": qty, "buy_price": round(px, 2), "buy_charges": round(ch, 2),
         "buy_time": f"{now_ist():%Y-%m-%d %H:%M} IST"}
    f.write_text(json.dumps(t, indent=2))
    msg = (f"🧪 <b>Demo trade (virtual money)</b>\n🟢 Bought {qty} {symbol} @ ₹{px:,.2f} = ₹{qty * px:,.2f}\n"
           f"Charges ₹{ch:.2f}. Will sell at today's close.")
    print(msg.replace("<b>", "").replace("</b>", ""))
    from .notify import send
    send(msg)
    return t


def sell(settings, price_fn=live_price):
    f = _file(settings)
    if not f.exists() or json.loads(f.read_text()).get("status") != "open":
        raise SystemExit("No open demo trade.")
    t = json.loads(f.read_text())
    px = price_fn(t["symbol"])
    ch = leg_charges(t["qty"] * px, "SELL", "MIS", t["symbol"]).total
    gross = t["qty"] * (px - t["buy_price"])
    net = gross - t["buy_charges"] - ch
    t.update(status="closed", sell_price=round(px, 2), sell_charges=round(ch, 2), gross=round(gross, 2),
             net=round(net, 2), sell_time=f"{now_ist():%Y-%m-%d %H:%M} IST")
    f.write_text(json.dumps(t, indent=2))
    (settings.reports_dir / f"demo_trade_{t['sell_time'][:10]}.json").write_text(json.dumps(t, indent=2))
    msg = (f"🧪 <b>Demo trade result (virtual money)</b>\n"
           f"{t['symbol']}: bought {t['qty']} @ ₹{t['buy_price']:,.2f} ({t['buy_time'][11:]}), "
           f"sold @ ₹{px:,.2f}\n"
           f"Price move: {'+' if gross >= 0 else '-'}₹{abs(gross):,.2f}\n"
           f"Charges: ₹{t['buy_charges'] + ch:,.2f}\n"
           f"{'✅' if net > 0 else '🔴'} <b>Net profit: {'+' if net >= 0 else '-'}₹{abs(net):,.2f}</b>")
    print(msg.replace("<b>", "").replace("</b>", ""))
    from .notify import send
    send(msg)
    return t
