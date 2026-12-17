"""Paper trading: fetches real market data, runs the strategy, and simulates fills with
the same SimEngine as the backtester. Never places orders. State persists between runs,
so you can run it once a day (daily strategies) or in a loop (intraday)."""
from __future__ import annotations

import logging
import pickle
import time as _time
from datetime import datetime, timedelta

import pandas as pd

from . import data as D
from .engine import SimEngine
from .journal import Journal
from .markets import is_market_open
from .risk import RiskManager

log = logging.getLogger(__name__)


def _engine(settings, strategy):
    p = settings.state_dir / f"paper_{strategy.name}.pkl"
    if p.exists():
        with open(p, "rb") as f:
            eng = pickle.load(f)
        eng.risk.kill_file = settings.kill_file
        return eng, p
    risk = RiskManager(settings.risk, settings.state_dir / f"paper_{strategy.name}_risk.json", settings.kill_file,
                       strategy.product, settings.etf_tax_rates)
    eng = SimEngine(strategy, risk, settings.slippage_pct, 0.0, settings.etf_tax_rates)
    eng._logged_events = eng._logged_trades = 0
    return eng, p


def paper_once(settings, strategy, kite=None, data=None, now=None):
    eng, path = _engine(settings, strategy)
    if getattr(strategy, "_client", None) is not None and getattr(eng.strategy, "_client", 1) is None:
        eng.strategy._client = strategy._client     # API clients aren't saved with the state
    strategy = eng.strategy  # keep strategy state across runs
    eng.run_start_equity = eng.equity()          # for the run summary (Telegram)
    j = Journal(settings.state_dir / "journal.db", "paper", strategy.name)
    if data is None:
        start = (datetime.now() - timedelta(days=700)).strftime("%Y-%m-%d") if strategy.timeframe == "day" else None
        data = D.load(settings, strategy.symbols, strategy.timeframe, start=start, kite=kite,
                      skip_missing=getattr(strategy, "tolerate_missing", False))
    data = {s: D.drop_incomplete_bar(df, strategy.timeframe, now) for s, df in data.items()}
    if all(df.empty for df in data.values()):
        print(f"[paper:{strategy.name}] WARNING: no market data returned; nothing to do.")
        return eng
    data = strategy.prepare({s: df for s, df in data.items() if not df.empty})
    times = sorted(set().union(*[df.index for df in data.values()]))
    new = [t for t in times if eng.last_t is None or t > eng.last_t]
    if eng.last_t is None:
        new = new[-1:]   # first run: start from the latest closed bar, don't replay history
    for t in new:
        bars = {s: df.loc[t] for s, df in data.items() if t in df.index}
        hist = {s: df.loc[:t] for s, df in data.items()}
        lbd = {}
        for s, df in data.items():
            later = df.index[df.index > t]
            lbd[s] = len(later) > 0 and later[0].date() != t.date()
        sigs = eng.step(t, bars, hist, lbd)
        for sg in sigs:
            j.signal(sg.symbol, type(sg).__name__.upper(), getattr(sg, "ref_price", None), getattr(sg, "stop", None),
                     getattr(sg, "target", None), None, sg.reason, ts=t)
            log.info("SIGNAL %s %s %s", t, type(sg).__name__, sg)
    eng.run_events = list(eng.events[eng._logged_events:])
    eng.run_bars = len(new)
    for ev in eng.events[eng._logged_events:]:
        j.signal("-", ev[1], note=ev[2], ts=ev[0])
        log.info("%s %s %s", ev[0], ev[1], ev[2])
    eng._logged_events = len(eng.events)
    for tr in eng.trades[eng._logged_trades:]:
        j.trade(tr)
    eng._logged_trades = len(eng.trades)
    j.equity(eng.equity(), eng.cash, ts=eng.last_t)
    plan = getattr(strategy, "last_plan", None)
    if plan and plan.get("date") and not getattr(eng, "_plan_saved", None) == plan["date"]:
        import json
        f = settings.reports_dir / f"claude_plan_{plan['date']}.json"
        f.write_text(json.dumps(plan, indent=2))
        eng._plan_saved = plan["date"]
        print(f"[paper:{strategy.name}] Claude's decisions -> {f}")
        for x in plan.get("sells", []):
            print(f"  SELL {x.get('symbol')}: {x.get('reason', '')}")
        for x in plan.get("buys", []):
            print(f"  BUY {x.get('symbol')} (stop {x.get('stop_price')}): {x.get('reason', '')}")
        for x in plan.get("raise_stops", []):
            print(f"  RAISE STOP {x.get('symbol')} to {x.get('new_stop')}")
        if plan.get("error"):
            print(f"  Claude call failed: {plan['error']}")
        if plan.get("market_view"):
            print("  view:", plan["market_view"])
    with open(path, "wb") as f:
        pickle.dump(eng, f)
    print(f"[paper:{strategy.name}] bars processed: {len(new)}  equity Rs {eng.equity():.2f}  "
          f"open: {list(eng.positions)}  queued for next bar: {[type(s).__name__ + ' ' + s.symbol for s in eng.pending]}")
    if eng.risk.blocked_reason():
        print("  BLOCKED:", eng.risk.blocked_reason())
    return eng


def paper_loop(settings, strategy, kite=None, every_sec=60):
    print("Paper loop running. Ctrl+C to stop.")
    while True:
        if is_market_open():
            try:
                paper_once(settings, strategy, kite)
            except Exception as e:  # keep the loop alive, but say so loudly
                log.exception("paper run failed: %s", e)
        _time.sleep(every_sec)
