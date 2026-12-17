"""Morning check for claude_picks (PAPER ONLY), run about 30 minutes before the 9:15 open.

The evening run decides on the day's close and queues orders for the next open. Overnight
(or over a weekend) big news can arrive. This step lets Claude read that news and do only
two risk-reducing things:
  - cancel a queued buy
  - sell a holding at the open
It can never add a buy or change a stop. If there is nothing queued and nothing held, it
does not call Claude at all (no cost). If the call fails, last evening's plan stands.
The rules bot (stock_momentum) is never touched, so the comparison stays fair.
"""
from __future__ import annotations

import json
import logging
import pickle
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from .journal import Journal
from .strategies import Entry, Exit

log = logging.getLogger(__name__)
STRATEGY = "claude_picks"
MAX_AGE_DAYS = 5          # ignore state whose last close is older than this (stale)


def enforce(plan, pending, positions) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Keep only cancels of queued buys and exits of real holdings."""
    queued_buys = {s.symbol for s in pending if isinstance(s, Entry)}
    queued_exits = {s.symbol for s in pending if isinstance(s, Exit)}
    cancels, exits, seen = [], [], set()
    for c in plan.cancel_buys:
        if c.symbol in queued_buys and c.symbol not in seen:
            cancels.append((c.symbol, c.reason)); seen.add(c.symbol)
    for x in plan.exit_now:
        if x.symbol in positions and x.symbol not in queued_exits and x.symbol not in seen:
            exits.append((x.symbol, x.reason)); seen.add(x.symbol)
    return cancels, exits


def premarket_once(settings, now: datetime | None = None, client=None):
    now = now or datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)   # runners use UTC
    if now.weekday() < 5 and (now.hour, now.minute) >= (9, 15):
        # Queued orders fill at today's 9:15 open. Changing them after the open would use news
        # the bot could not have acted on in time, which flatters paper results. Skip.
        print(f"[premarket] it is {now:%H:%M} IST, after the 9:15 open; too late to change today's orders")
        return None
    done = settings.reports_dir / f"claude_premarket_{now:%Y-%m-%d}.json"
    if done.exists():
        print(f"[premarket] already reviewed this morning ({done.name}); skipping")
        return None
    path = settings.state_dir / f"paper_{STRATEGY}.pkl"
    if not path.exists():
        print("[premarket] no claude_picks paper state yet; nothing to review")
        return None
    with open(path, "rb") as f:
        eng = pickle.load(f)
    st = eng.strategy
    if client is not None:
        st._client = client
    buys = [s for s in eng.pending if isinstance(s, Entry)]
    if not buys and not eng.positions:
        print("[premarket] nothing queued and nothing held; no Claude call needed")
        return None
    if eng.last_t is None or (pd.Timestamp(now).normalize() - pd.Timestamp(eng.last_t).normalize()).days > MAX_AGE_DAYS:
        print(f"[premarket] last close {eng.last_t} is too old; skipping")
        return None

    q = [{"symbol": s.symbol, "ref_price": round(s.ref_price, 2), "stop": round(s.stop, 2), "reason": s.reason}
         for s in buys]
    held = [{"symbol": sym, "qty": p.qty, "entry_price": round(p.entry_price, 2), "stop": round(p.stop, 2),
             "entry_date": str(p.entry_time.date())} for sym, p in eng.positions.items()]
    prompt = (f"Now: {now:%Y-%m-%d %H:%M} IST, before the open. Last close used: {pd.Timestamp(eng.last_t).date()}.\n\n"
              f"Buys queued for today's open:\n{json.dumps(q) if q else 'none'}\n\n"
              f"Holdings:\n{json.dumps(held) if held else 'none'}")
    from .feeds import digest
    if (d := digest()):
        prompt += "\n\n" + d
    from .claude_picks import PREMARKET_SYSTEM, PremarketPlan
    try:
        plan = st._ask(prompt, output=PremarketPlan, system=PREMARKET_SYSTEM)
    except Exception as e:
        log.error("premarket: Claude call failed, keeping last evening's plan: %s", e)
        print(f"[premarket] Claude call failed ({e}); keeping last evening's plan")
        return None

    cancels, exits = enforce(plan, eng.pending, eng.positions)
    cancel_set = {s for s, _ in cancels}
    eng.pending = [s for s in eng.pending if not (isinstance(s, Entry) and s.symbol in cancel_set)]
    for sym, why in exits:
        eng.pending.append(Exit(sym, f"claude premarket: {why}"[:200]))
    j = Journal(settings.state_dir / "journal.db", "paper", STRATEGY)
    ts = pd.Timestamp(now)
    for sym, why in cancels:
        j.signal(sym, "CANCEL_BUY", note=f"claude premarket: {why}"[:200], ts=ts)
    for sym, why in exits:
        j.signal(sym, "EXIT", note=f"claude premarket: {why}"[:200], ts=ts)
    with open(path, "wb") as f:
        pickle.dump(eng, f)

    out = {"time": f"{now:%Y-%m-%d %H:%M}", **plan.model_dump(),
           "applied": {"cancelled": [s for s, _ in cancels], "exit_at_open": [s for s, _ in exits]}}
    rep = settings.reports_dir / f"claude_premarket_{now:%Y-%m-%d}.json"
    rep.write_text(json.dumps(out, indent=2))
    print(f"[premarket] Claude's morning review -> {rep}")
    for sym, why in cancels:
        print(f"  CANCEL BUY {sym}: {why}")
    for sym, why in exits:
        print(f"  EXIT AT OPEN {sym}: {why}")
    if not cancels and not exits:
        print("  no changes: last evening's plan stands")
    if plan.market_view:
        print("  view:", plan.market_view)
    _notify(settings, now, cancels, exits, plan.market_view)
    return out


def _notify(settings, now, cancels, exits, view):
    from .notify import esc, send
    lines = [f"🌅 <b>kitebot morning check</b> · {now:%a %d %b, %H:%M} IST", "<i>Virtual money only.</i>", ""]
    lines += [f"❌ Cancelled buy of {s}: {esc(w)}" for s, w in cancels]
    lines += [f"🔴 Selling {s} at the open: {esc(w)}" for s, w in exits]
    if not cancels and not exits:
        lines.append("✅ No changes: last evening's plan stands.")
    if view:
        lines += ["", f"🤖 {esc(view[:700])}"]
    send("\n".join(lines))
