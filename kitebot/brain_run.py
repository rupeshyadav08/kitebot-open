"""Runs one smart_bot check with live data: `python -m kitebot bot-tick`. PAPER ONLY."""
from __future__ import annotations

import json
import os
import time as time_mod
from datetime import date, datetime
from pathlib import Path

from . import agent as A
from . import brain as B
from . import options_bot as O
from .markets import now_ist
from .notify import esc, send


# Since 26 Nov: same-day stock trades only on a fixed, liquid watchlist instead of the whole
# Nifty 100 (backtest: the scan lost Rs 13.6k on Nifty 100 vs Rs 3.4k on this list over 60 days).
# STOCK_WATCHLIST="" goes back to the full universe.
WATCHLIST = os.environ.get("STOCK_WATCHLIST", "HDFCBANK ICICIBANK SBIN AXISBANK FEDERALBNK BAJFINANCE TMPV M&M "
                           "MARUTI RELIANCE INFY LT BHARTIARTL TATASTEEL SUNPHARMA").split()


def fetch_all(settings, today: str, held=()):
    from .agent_run import download as stock_download
    from .options_run import download as index_download
    from .universe import load_universe
    syms = list(WATCHLIST) or load_universe(settings)[0]
    syms += [s for s in held if s not in syms]
    sb, sd = stock_download(syms + list(A.INDEX_ETFS), settings.data_dir, today)
    ib, idd, vix = index_download(settings.data_dir, today)
    return sb, sd, ib, idd, vix


def rs(x: float, sign=False) -> str:
    return ("+" if sign and x >= 0 else "-" if x < 0 else "") + f"₹{abs(x):,.0f}"


def _what(t: dict) -> str:
    return O.name(t) if t.get("type") == "option" or "underlying" in t else t["symbol"]


def message(rep: dict, st: B.State, end_of_day: bool) -> str | None:
    lines = []
    for p in rep["opened"]:
        if p["type"] == "option":
            lines.append(f"🟢 Bought {p['lots']} lot ({p['qty']}) {O.name(p)} @ ₹{p['entry']:,.2f} = {rs(p['qty'] * p['entry'])}\n"
                         f"   stop ₹{p['stop']:,.2f}, target ₹{p['target']:,.2f}"
                         + (f", exit if index closes {'below' if p['kind'] == 'CE' else 'above'} {p['invalidation']:,.0f}"
                            if p.get("invalidation") else "") + f"\n   {esc(p['reason'][:200])}")
        else:
            lines.append(f"🟢 Bought {p['qty']} {p['symbol']} @ ₹{p['entry']:,.2f} ({p['horizon']}, {esc(p['setup'])}) · "
                         f"stop ₹{p['stop']:,.2f}, target ₹{p['target']:,.2f}\n   {esc(p['reason'][:200])}")
        links = [f'<a href="{esc(u["url"])}">{esc(u["title"][:40] or "link")}</a>' for u in p.get("sources", [])[:3]]
        if links:
            lines.append("   📰 " + " · ".join(links))
    for t in rep["closed"]:
        why = t.get("exit_reason") or t.get("reason") or ""
        lines.append(f"{'✅' if t['net'] > 0 else '🔴'} Sold {_what(t)} @ ₹{t['exit']:,.2f}: net {rs(t['net'], True)} · {esc(why[:90])}")
    if not lines and not end_of_day:
        return None
    head = f"🧠 <b>smart_bot</b> (paper) · {rep['time'][11:16]} IST"
    if end_of_day:
        today = [t for t in st.trades if t["closed"][:10] == st.day]
        head = f"🌇 <b>smart_bot day summary</b> (paper) · {st.day}"
        lines.append(f"Trades closed today: {len(today)}, net {rs(sum(t['net'] for t in today), True)}")
        for s, p in st.stocks.items():
            lines.append(f"Holding {p['qty']} {s} ({p['horizon']}): bought ₹{p['entry']:,.2f}, now ₹{st.prices.get(s, p['entry']):,.2f}")
        for i, p in st.options.items():
            lines.append(f"Holding {O.name(p)}: bought ₹{p['entry']:,.2f}, now about ₹{st.marks.get(i, p['entry']):,.2f}")
        usd = st.api_usd.get(st.day, 0.0)
        lines.append(f"Research calls today: {st.calls['big']} (Opus {st.calls.get('opus', 0)}, Sonnet {st.calls.get('sonnet', 0)}), "
                     f"quick checks: {st.calls['small']}, "
                     f"Claude API about ${usd:.2f} (~₹{usd * USD_INR:,.0f})")
    eq = st.equity()
    lines.append(f"Equity {rs(eq)} ({rs(eq - st.start_capital, True)} since ₹{st.start_capital:,.0f} start · goal ₹1,00,000)")
    if st.halted:
        lines.append(f"Halted: {st.halted}")
    if rep.get("view"):
        lines.append(f"🤖 {esc(rep['view'][:450])}")
    lines.append("<i>Option prices: real live quotes.</i>" if rep.get("prices") == "kite"
                 else "<i>Option prices are estimates (no live quotes connected).</i>")
    return head + "\n" + "\n".join(lines)


def run(settings, now: datetime | None = None, client=None, fetch=None, quotes="auto", watch_on: bool = True) -> dict:
    now = now or now_ist()
    path = settings.state_dir / "brain.json"
    st = B.load_state(path)
    if now.weekday() >= 5 or not (A.OPEN <= now.time() <= A.CLOSE.replace(minute=45)):
        print(f"[{B.NAME}] market closed at {now:%a %H:%M}; nothing to do")
        return {"skipped": "market closed"}
    if now.date() in O.NSE_HOLIDAYS:
        print(f"[{B.NAME}] NSE holiday {now.date()}; nothing to do")
        return {"skipped": "NSE holiday"}
    sb, sd, ib, idd, vix = (fetch or (lambda d: fetch_all(settings, d, held=list(st.stocks))))(now.date().isoformat())
    if quotes == "auto":
        from .kite_quotes import connect_any
        quotes = connect_any(settings, now.date())
    rep = B.tick(st, sb, sd, ib, idd, vix, min(now, datetime.combine(now.date(), A.CLOSE)), client=client, quotes=quotes)
    B.save_state(st, path)
    marker = settings.state_dir / f"brain_eod_{now.date().isoformat()}"
    end_of_day = now.time() >= A.SAME_DAY_EXIT.replace(minute=25) and not marker.exists()
    if end_of_day:
        for old in settings.state_dir.glob("brain_eod_*"):
            old.unlink()
        marker.touch()
    print(f"[{B.NAME}] {rep['time']} prices {rep['prices']} VIX {vix:.2f} equity Rs {st.equity():,.2f} cash Rs {st.cash:,.2f} "
          f"stocks {list(st.stocks)} options {[O.name(p) for p in st.options.values()]} candidates {rep['candidates']} "
          f"API ~${st.api_usd.get(st.day, 0):.2f} today "
          f"{('skipped: ' + rep['skipped']) if rep.get('skipped') else ''}")
    for p in rep["opened"]:
        if p["type"] == "option":
            print(f"  BUY {p['qty']} {O.name(p)} @ {p['entry']} stop {p['stop']} target {p['target']} "
                  f"invalidation {p.get('invalidation')}: {p['reason']}")
        else:
            print(f"  BUY {p['qty']} {p['symbol']} @ {p['entry']} [{p['horizon']}/{p['setup']}] stop {p['stop']} target {p['target']}: {p['reason']}")
    for t in rep["closed"]:
        print(f"  SELL {_what(t)} @ {t['exit']} net {t['net']:+.2f} ({t.get('exit_reason') or t.get('reason')})")
    for s, why in rep["rejected"]:
        print(f"  rejected {s}: {why}")
    if rep.get("view"):
        print("  view:", rep["view"])
    asked = rep.get("asked") or {}
    if asked.get("search_errors"):
        print(f"  web search errors: {asked['search_errors']} ({len(asked.get('sources', []))} pages still found)")
    for u in asked.get("sources", [])[:8]:
        print(f"  source: {u['title']} {u['url']}")
    msg = message(rep, st, end_of_day)
    if msg:
        send(msg)
    mirror = live_mirror(settings, quotes)
    mirror(st, [t for t in rep["closed"] if t.get("type") == "option"], now)
    try:
        record_quotes(settings, now, quotes, ib)
    except Exception as e:                       # the recorder must never break a trading tick
        print(f"  quote recorder failed: {type(e).__name__}")
    if watch_on:
        watch(settings, st, path, quotes, on_tick=mirror)
    with open(settings.reports_dir / "bot_trades.json", "w") as f:
        json.dump({"equity": round(st.equity(), 2), "trades": st.trades}, f, indent=1)
    return rep


USD_INR = float(os.environ.get("USD_INR", "88"))
RECORD_STRIKES = int(os.environ.get("BOT_RECORD_STRIKES", "20"))   # strikes each side of ATM


def record_quotes(settings, now: datetime, quotes, idx_bars: dict) -> int:
    """Shadow data for the option-selling study: real NIFTY bid/ask for the two nearest expiries,
    ATM +/- RECORD_STRIKES strikes, appended to reports/option_quotes/<day>.csv each tick. Paper research only."""
    exps_all = getattr(quotes, "expiries", None)
    df = idx_bars.get("NIFTY") if idx_bars else None
    if quotes is None or not exps_all or df is None or df.empty:
        return 0
    exps = [e for e in exps_all.get("NIFTY", []) if e >= now.date()][:2]
    spot = float(df["close"].iloc[-1])
    step = O.UNDERLYINGS["NIFTY"]["step"]
    k0 = round(spot / step) * step
    keys = [O.kq("NIFTY", e, float(k0 + i * step), kind) for e in exps
            for i in range(-RECORD_STRIKES, RECORD_STRIKES + 1) for kind in ("CE", "PE")]
    got = quotes.prices(keys)
    if not got:
        return 0
    d = settings.reports_dir / "option_quotes"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{now.date().isoformat()}.csv"
    new = not f.exists()
    with open(f, "a") as out:
        if new:
            out.write("time,spot,expiry,strike,kind,bid,ask,last\n")
        for k, q in got.items():
            _, e, strike, kind = k
            out.write(f"{now:%H:%M},{spot:.1f},{e},{strike:.0f},{kind},{q['bid']},{q['ask']},{q['last']}\n")
    return len(got)
WATCH_SEC = int(os.environ.get("BOT_WATCH_SEC", "300"))
WATCH_TIMES = int(os.environ.get("BOT_WATCH_TIMES", "2"))


def live_mirror(settings, quotes):
    """Shadow (dry-run) or, only when ANGEL_LIVE_ORDERS=true + a trading key, real Angel orders that follow
    the paper option book. Returns f(st, closed_trades, now); never raises into the trading tick."""
    by_key = getattr(quotes, "by_key", None)
    from . import angel_orders as AO
    tell = lambda text: send(f"⚠️ <b>REAL ORDERS</b>: {esc(text)}")
    configured = AO.live_configured()
    if not by_key:
        if configured:
            print("  [live] no Angel contracts loaded: real orders not checked this time")
            tell("no Angel connection at this check, so real positions were not checked. Please look in the Angel app.")
        return lambda *a, **k: None
    api = None
    if configured:
        for attempt in range(3):
            try:
                from .angel_quotes import trade_login
                api = trade_login()
                break
            except Exception as e:
                print(f"  [live] trading login failed ({type(e).__name__})")
                time_mod.sleep(3)
        if api is None:
            # never fall back to dry-run here: it would mark a real position as sold
            tell("Angel trading login failed, nothing was sent. Open positions stay on record and are retried at the next check.")
            return lambda *a, **k: None
    # the real-money record stays on this machine: state/ is replaced from GitHub before every run
    path = (Path(os.environ.get("KITEBOT_LIVE_DIR", str(Path.home() / ".kitebot_live"))) / "angel_live.json"
            if api is not None else settings.state_dir / "angel_live.json")
    orders = AO.Orders(api, by_key, path, settings.reports_dir / "live_orders", live=api is not None, alert=tell)

    def f(st, closed, now):
        try:
            orders.reconcile(now.replace(tzinfo=None), st.options, quotes, closed,
                             lambda p: O.kq(p["underlying"], date.fromisoformat(p["expiry"]), p["strike"], p["kind"]))
        except Exception as e:
            print(f"  [live] order mirror failed: {type(e).__name__}: {str(e)[:80]}")
            if orders.live:
                tell(f"order check failed ({type(e).__name__}). Please look in the Angel app.")
    return f


def watch(settings, st, path, quotes, sleep=time_mod.sleep, clock=now_ist, on_tick=None) -> list[dict]:
    """While an option is open, recheck its live bid every 5 minutes until the next 15-minute tick,
    so a stop is not missed by up to 15 minutes."""
    closed = []
    if quotes is None or not hasattr(quotes, "prices"):
        return closed
    for _ in range(WATCH_TIMES):
        if not st.options:
            break
        sleep(WATCH_SEC)
        t = clock()
        if t.time() >= O.OPT_TIME_EXIT:
            break
        got = B.quick_watch(st, quotes, t.replace(second=0, microsecond=0, tzinfo=None))
        B.save_state(st, path)
        if on_tick:
            on_tick(st, [x for x in got if x.get("type") == "option"], t)
        for x in got:
            print(f"  SELL {_what(x)} @ {x['exit']} net {x['net']:+.2f} ({x.get('exit_reason')}) at {t:%H:%M}")
            send(f"smart_bot SELL {esc(_what(x))} @ {x['exit']} net Rs {x['net']:+,.0f} ({esc(x.get('exit_reason') or '')})")
        closed += got
    return closed


def summary(settings) -> None:
    """Printed in the evening run so smart_bot shows in the daily log and README."""
    path = settings.state_dir / "brain.json"
    if not path.exists():
        print(f"[{B.NAME}] no trades yet (starts with Rs {B.START_CAPITAL:,.0f})")
        return
    st = B.load_state(path)
    eq = st.equity()
    print(f"# {B.NAME} (the one trading bot: stocks + Nifty/Bank Nifty options, paper)")
    print(f"[{B.NAME}] equity Rs {eq:,.2f} ({eq / st.start_capital * 100 - 100:+.1f}% since Rs {st.start_capital:,.0f} start, "
          f"goal Rs 1,00,000){' · ' + st.halted if st.halted else ''}")
    for t in [t for t in st.trades if t["closed"][:10] == st.day]:
        print(f"  {_what(t)}: bought {t['entry']} sold {t['exit']} net Rs {t['net']:+.2f} ({(t.get('exit_reason') or t.get('reason') or '')[:60]})")
    for s, p in st.stocks.items():
        print(f"  holding {p['qty']} {s} ({p['horizon']}): bought {p['entry']}, now {st.prices.get(s, p['entry'])}")
    for i, p in st.options.items():
        print(f"  holding {O.name(p)} x{p['qty']}: bought {p['entry']}, now about {st.marks.get(i, p['entry'])}")
    if st.trades:
        wins = sum(t["net"] > 0 for t in st.trades)
        print(f"  all trades: {len(st.trades)}, {wins} winners, net Rs {sum(t['net'] for t in st.trades):+.2f}")
    if st.api_usd:
        tot = sum(st.api_usd.values())
        print(f"  Claude API (estimate from token counts): today ${st.api_usd.get(st.day, 0):.2f}, "
              f"{len(st.api_usd)} days logged ${tot:.2f} (~Rs {tot * USD_INR:,.0f})")


def after_exit_paths(settings, st, now: datetime) -> list:
    """For each option closed today: its real bid after the exit (best and at the 14:30 time exit), from the
    quote recorder, so the evening review can see whether selling early helped or hurt."""
    import csv
    f = settings.reports_dir / "option_quotes" / f"{now.date().isoformat()}.csv"
    if not f.exists():
        return []
    rows = list(csv.DictReader(open(f)))
    out = []
    for t in st.trades:
        if t.get("type") != "option" or t["closed"][:10] != now.date().isoformat():
            continue
        after = [r for r in rows if r["expiry"] == t["expiry"] and int(float(r["strike"])) == int(t["strike"])
                 and r["kind"] == t["kind"] and r["time"] > t["closed"][11:16] and r["time"] <= O.OPT_TIME_EXIT.strftime("%H:%M")]
        if not after:
            continue
        bids = [(r["time"], float(r["bid"])) for r in after]
        best = max(bids, key=lambda x: x[1])
        q = t["qty"]
        out.append({"trade": O.name(t), "sold_at": t["exit"], "sold_time": t["closed"][11:16], "why_sold": t.get("exit_reason"),
                    "best_bid_after": best[1], "best_time": best[0], "bid_at_time_exit": bids[-1][1],
                    "rs_if_held_to_time_exit": round((bids[-1][1] - t["exit"]) * q),
                    "rs_at_best_after": round((best[1] - t["exit"]) * q)})
    return out


def reflect(settings, client=None, now: datetime | None = None) -> None:
    """Evening: smart_bot reviews its day and updates its own lessons (paper only)."""
    path = settings.state_dir / "brain.json"
    if not path.exists():
        return
    st = B.load_state(path)
    try:
        now = now or now_ist()
        review = B.reflect(st, client=client, now=now, after_exit=after_exit_paths(settings, st, now))
    except Exception as e:                      # a failed review must never break the evening run
        print(f"[{B.NAME}] evening review failed: {e}")
        return
    if not review:
        print(f"[{B.NAME}] evening review: nothing to review today")
        return
    B.save_state(st, path)
    print(f"[{B.NAME}] evening review: {review}")
    for x in st.lessons:
        print(f"  lesson: {x}")
    send(f"🧠 <b>smart_bot evening review</b> (paper) · {st.day}\n{esc(review)}\n\n<b>Lessons now:</b>\n"
         + "\n".join(f"• {esc(x)}" for x in st.lessons))


def angel_check(settings) -> None:
    """Log in to Angel One (data only) and print live Nifty option quotes near the money. No orders."""
    from .angel_quotes import connect
    from .kite_quotes import key
    q = connect(settings, now_ist().date())
    if q is None:
        print("[angel] not connected: check ANGEL_* keys in ~/.kitebot.env")
        return
    now = now_ist()
    for und in O.UNDERLYINGS:
        exp = O.expiry_of(und, now, q)
        strikes = sorted({k[2] for k in q.by_key if k[0] == und and k[1] == exp.isoformat()})
        if not strikes:
            print(f"[angel] {und}: no contracts for {exp}")
            continue
        mid = strikes[len(strikes) // 2]
        ks = [key(und, exp, s, t) for s in strikes if abs(s - mid) <= 2 * O.UNDERLYINGS[und]["step"] for t in ("CE", "PE")]
        for k, v in sorted(q.prices(ks).items()):
            print(f"[angel] {k[0]} {k[2]} {k[3]} {k[1]}: bid {v['bid']} ask {v['ask']} last {v['last']}")
