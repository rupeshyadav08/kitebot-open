"""Command line entry point:  python -m kitebot <command> [options]

  universe  [--refresh]                             show / download the Nifty 100 list (stock_momentum)
  backtest  --strategy rsi2 [--from 2015-01-01] [--to ...] [--source csv|yfinance|kite|synthetic]
  fetch     --symbol NIFTYBEES [--interval day]      save data/<SYMBOL>.csv (--symbol nifty100 = whole universe)
  login                                              daily Kite login
  logout                                             invalidate today's token (do this daily)
  paper     --strategy rsi2 [--loop]                 simulate on live data, no orders
  live      --strategy rsi2 --confirm-live [--loop]  real orders, hard risk limits
  daily                                              paper-run stock_momentum (+ claude_picks if a key is set), compare
  compare   [--mode paper]                           side-by-side results of every strategy
  report    [--mode paper|live] [--date YYYY-MM-DD]  daily P&L report
  kill      [--flatten]                              kill switch on (optionally close bot positions)
  unkill                                             kill switch off
  reset-halt --mode paper|live --strategy NAME       clear a drawdown halt (think first!)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from logging.handlers import TimedRotatingFileHandler

from .config import load_settings
from .strategies import STRATEGIES, make_strategy


def _setup_logging(settings):
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = TimedRotatingFileHandler(settings.state_dir / "kitebot.log", when="midnight", backupCount=60)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.setLevel(logging.WARNING)
    root.handlers = [fh, sh]


def _strategy_kwargs(a, s=None):
    kw = {}
    if a.strategy in ("stock_momentum", "claude_picks"):
        from .universe import load_membership, load_universe
        kw["symbols"] = a.symbols.split(",") if a.symbols else load_universe(s)[0]
        kw["membership"] = load_membership(s)
        if a.strategy == "claude_picks":
            kw.pop("membership")
        if getattr(a, "rebalance", None) and a.strategy == "stock_momentum":
            kw["rebalance"] = a.rebalance
        return kw
    if a.symbols:
        syms = a.symbols.split(",")
        kw = {"symbols": syms} if a.strategy == "etf_momentum" else {"symbol": syms[0]}
    return kw


def _universe_note(s, st):
    if st.name != "stock_momentum":
        return
    from .universe import load_universe
    print(f"Universe: {len(st.stocks)} stocks from {load_universe(s)[1]}")
    if not st.membership:
        print("WARNING: no data/universe_history.csv, so the backtest uses TODAY's index members for every past\n"
              "date (survivorship bias). Results will look better than reality.\n")


def cmd_backtest(s, a):
    from . import data as D
    from .backtest import buy_and_hold, run_backtest, synthetic_data
    st = make_strategy(a.strategy, **_strategy_kwargs(a, s))
    if getattr(st, "no_backtest", False):
        raise SystemExit(f"{st.name} can't be backtested: Claude already knows what happened in past years. "
                         "Compare it on paper instead.")
    _universe_note(s, st)
    if a.source == "synthetic":
        data = synthetic_data(st.symbols, intraday=st.timeframe != "day", n=1500 if st.timeframe == "day" else 75 * 60)
        print("WARNING: synthetic random-walk data. These numbers only prove the code runs.\n")
    else:
        if a.source:
            object.__setattr__(s, "data_source", a.source)
        kite = None
        if s.data_source == "kite":
            from .auth import get_kite
            kite = get_kite(s)
        data = D.load(s, st.symbols, st.timeframe, a.date_from, a.date_to, kite=kite,
                      skip_missing=getattr(st, "tolerate_missing", False))
    fixed = s.monthly_fixed_cost if a.fixed_monthly is None else a.fixed_monthly
    slip = s.slippage_pct if a.slippage is None else a.slippage
    res = run_backtest(st, data, s.risk, slip, fixed, s.etf_tax_rates)
    names = f"{len(data)} symbols" if len(st.symbols) > 10 else ", ".join(st.symbols)
    print(f"Strategy {st.name} on {names} | slippage {slip}%/side | fixed costs Rs {fixed}/month")
    for k, v in res["stats"].items():
        print(f"  {k:24s} {v}")
    bench = [st.market] if st.name == "stock_momentum" else st.symbols
    for sym in bench:
        if sym in data:
            print(f"  buy&hold {sym:15s} {buy_and_hold(data[sym], s.risk.starting_capital)}% (before charges)")
    out = s.reports_dir / f"backtest_{st.name}.csv"
    if not res["trades"].empty:
        res["trades"].to_csv(out, index=False)
        res["equity"].to_csv(s.reports_dir / f"backtest_{st.name}_equity.csv", header=["equity"])
        print(f"\nTrades -> {out}")
    if "monthly" in res:
        print("\nMonthly returns %:\n", (res["monthly"] * 100).round(2).to_string())


def cmd_fetch(s, a):
    from . import data as D
    if a.source:
        object.__setattr__(s, "data_source", a.source)
    kite = None
    if s.data_source == "kite":
        from .auth import get_kite
        kite = get_kite(s)
    if a.symbol.lower() == "nifty100":
        from .universe import load_universe
        syms = load_universe(s)[0] + ["NIFTYBEES"]
    else:
        syms = a.symbol.split(",")
    for sym in syms:
        got = D.load(s, [sym], a.interval, a.date_from, a.date_to, kite=kite, skip_missing=len(syms) > 1)
        if sym not in got:
            continue
        df = got[sym]
        p = s.data_dir / f"{sym}.csv"
        df.rename_axis("date").to_csv(p)
        print(f"{sym}: {len(df)} bars {df.index[0]} .. {df.index[-1]} -> {p}")


def cmd_paper(s, a):
    from .paper import paper_loop, paper_once
    st = make_strategy(a.strategy, **_strategy_kwargs(a, s))
    kite = None
    if s.data_source == "kite":
        from .auth import get_kite
        kite = get_kite(s)
    if a.loop:
        paper_loop(s, st, kite)
    else:
        paper_once(s, st, kite)


def cmd_live(s, a):
    from .auth import get_kite
    from .live import LiveTrader, live_loop
    if not a.confirm_live:
        raise SystemExit("Refusing: pass --confirm-live to place real orders.")
    st = make_strategy(a.strategy, **_strategy_kwargs(a, s))
    if getattr(st, "paper_only", False):
        raise SystemExit(f"Refusing: {st.name} is paper/backtest only until its trailing stop is wired to live GTTs.")
    tr = LiveTrader(s, st, get_kite(s))
    print(f"LIVE {st.name}: virtual capital Rs {s.risk.starting_capital}, limits {s.risk}")
    if a.loop:
        live_loop(tr)
    else:
        tr.run_once()
        print(json.dumps({k: tr.st[k] for k in ("positions", "pending_entries", "pending_exits", "realized")},
                         indent=2, default=str))


def cmd_universe(s, a):
    from .universe import load_universe, refresh_universe
    if a.refresh:
        syms = refresh_universe(s)
        print(f"Saved official Nifty 100 list: {len(syms)} symbols")
    syms, src = load_universe(s)
    print(f"{len(syms)} symbols from {src}:\n" + " ".join(syms))


def cmd_daily(s, a):
    import os
    from .journal import compare
    from .paper import paper_once
    from .universe import refresh_universe, universe_file
    if not universe_file(s).exists():
        try:
            print(f"Downloaded official Nifty 100 list: {len(refresh_universe(s))} symbols")
        except Exception as e:
            print(f"Could not download the Nifty 100 list ({e}); using the bundled list")
    ns = argparse.Namespace(strategy="stock_momentum", symbols=None, rebalance=None)
    engines = {"stock_momentum": paper_once(s, make_strategy("stock_momentum", **_strategy_kwargs(ns, s)))}
    if os.environ.get("ANTHROPIC_API_KEY") and "claude_picks" in STRATEGIES:
        ns.strategy = "claude_picks"
        engines["claude_picks"] = paper_once(s, make_strategy("claude_picks", **_strategy_kwargs(ns, s)))
    else:
        print("[paper:claude_picks] skipped: no ANTHROPIC_API_KEY set")
    db = s.state_dir / "journal.db"
    print("\n" + compare(db, "paper", s.reports_dir))
    _notify_daily(s, engines)


def _notify_daily(s, engines):
    """One Telegram message per new trading day (a repeat run on the same day sends nothing)."""
    from .markets import now_ist
    from .notify import build_message, send
    if not any(getattr(e, "run_bars", 0) for e in engines.values() if e is not None):
        print("[telegram] no new trading day processed; nothing to send")
        return
    view = None
    cp = engines.get("claude_picks")
    plan = getattr(getattr(cp, "strategy", None), "last_plan", None) if cp is not None else None
    if plan and getattr(cp, "run_bars", 0):
        view = plan.get("market_view") or (f"Claude call failed: {plan['error']}" if plan.get("error") else None)
    send(build_message(f"Evening, {now_ist():%a %d %b}", engines, s.risk.starting_capital, view))


def cmd_premarket(s, a):
    import os
    from .premarket import premarket_once
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("[premarket] skipped: no ANTHROPIC_API_KEY set")
        return
    premarket_once(s)


def cmd_telegram_test(s, a):
    """Send the current paper state to Telegram, to check the bot token and chat id."""
    import pickle
    from .markets import now_ist
    from .notify import build_message, send
    engines = {}
    for name in ("stock_momentum", "claude_picks"):
        p = s.state_dir / f"paper_{name}.pkl"
        if p.exists():
            with open(p, "rb") as f:
                engines[name] = pickle.load(f)
    text = build_message(f"Test message, {now_ist():%a %d %b %H:%M}", engines, s.risk.starting_capital,
                         "If you can read this, Telegram updates are working.")
    if not send(text):
        raise SystemExit("Telegram test failed: check the TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets.")


def cmd_demo_buy(s, a):
    from .demo import buy
    buy(s, a.symbol.upper())


def cmd_demo_sell(s, a):
    from .demo import sell
    sell(s)


def cmd_agent_tick(s, a):
    from .agent_run import run
    run(s)


def cmd_options_tick(s, a):
    from .options_run import run
    run(s)


def cmd_bot_tick(s, a):
    from .brain_run import run
    run(s)


def cmd_angel_check(s, a):
    from .brain_run import angel_check
    angel_check(s)


def cmd_bot_reflect(s, a):
    from .brain_run import reflect
    reflect(s)


def cmd_bot_summary(s, a):
    from .brain_run import summary
    summary(s)


def cmd_fetch_index_history(s, a):
    from .history import fetch
    fetch()


def cmd_value_run(s, a):
    from .value_run import run
    run(s)


def cmd_kite_login_link(s, a):
    from .kite_login import send_link
    send_link(s)


def cmd_kite_login_poll(s, a):
    from .kite_login import poll
    r = poll(s)
    if r not in ("nothing new", "not set up"):
        print(f"[kite] {r}")


def cmd_options_summary(s, a):
    from .options_run import summary
    summary(s)


def cmd_options_check(s, a):
    from .options_run import check
    check(s)


def cmd_sources_test(s, a):
    from .sources_test import run
    run(s.reports_dir)


def cmd_test_flow(s, a):
    from .test_flow import run
    raise SystemExit(0 if run(s, a.at) else 1)


def cmd_compare(s, a):
    from .journal import compare
    db = s.state_dir / "journal.db"
    if not db.exists():
        raise SystemExit("No journal yet. Run paper mode first.")
    print(compare(db, a.mode, s.reports_dir))


def cmd_report(s, a):
    from .journal import daily_report
    db = s.state_dir / "journal.db"
    if not db.exists():
        raise SystemExit("No journal yet. Run paper or live mode first.")
    d = date.fromisoformat(a.date) if a.date else None
    print(daily_report(db, a.mode, d, s.reports_dir))


def cmd_kill(s, a):
    s.kill_file.write_text("on\n")
    print(f"KILL SWITCH ON ({s.kill_file}). No new orders will be placed by any mode.")
    if a.flatten:
        from .auth import get_kite
        from .live import LiveTrader
        kite = get_kite(s)
        for name in STRATEGIES:
            if (s.state_dir / f"live_{name}.json").exists():
                LiveTrader(s, make_strategy(name), kite).flatten("kill switch", emergency=True)
                print(f"  flatten orders sent for {name}. CHECK KITE to confirm everything is closed.")


def cmd_unkill(s, a):
    if s.kill_file.exists():
        s.kill_file.unlink()
    print("Kill switch off.")


def cmd_reset_halt(s, a):
    from .risk import RiskManager
    f = s.state_dir / f"{a.mode}_{a.strategy}_risk.json"
    rm = RiskManager(s.risk, f)
    print("Current halt:", rm.state.permanent_halt)
    if input("Type RESET to clear it: ").strip() == "RESET":
        rm.reset_permanent_halt()
        print("Cleared.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="kitebot", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env", default=None, help="path to .env (default ./.env)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def strat(sp):
        sp.add_argument("--strategy", required=True, choices=list(STRATEGIES))
        sp.add_argument("--symbols", default=None, help="comma separated, overrides the strategy default")
        sp.add_argument("--rebalance", choices=["weekly", "daily"], help="stock_momentum only: how often to look for new buys")

    b = sub.add_parser("backtest"); strat(b)
    b.add_argument("--from", dest="date_from"); b.add_argument("--to", dest="date_to")
    b.add_argument("--source", choices=["csv", "yfinance", "kite", "synthetic"])
    b.add_argument("--slippage", type=float); b.add_argument("--fixed-monthly", type=float)
    f = sub.add_parser("fetch"); f.add_argument("--symbol", required=True)
    f.add_argument("--interval", default="day"); f.add_argument("--from", dest="date_from"); f.add_argument("--to", dest="date_to")
    f.add_argument("--source", choices=["yfinance", "kite"])
    sub.add_parser("login"); sub.add_parser("logout")
    u = sub.add_parser("universe"); u.add_argument("--refresh", action="store_true")
    pp = sub.add_parser("paper"); strat(pp); pp.add_argument("--loop", action="store_true")
    lv = sub.add_parser("live"); strat(lv); lv.add_argument("--loop", action="store_true")
    lv.add_argument("--confirm-live", action="store_true")
    sub.add_parser("daily")
    db_ = sub.add_parser("demo-buy", help="one-off demo trade, kept apart from paper results")
    db_.add_argument("--symbol", default="ZYDUSLIFE")
    sub.add_parser("demo-sell", help="close the demo trade and report its profit")
    sub.add_parser("agent-tick", help="one 15-minute step of smart_agent (paper)")
    sub.add_parser("options-tick", help="one 15-minute step of the high-risk options_bot (paper)")
    tf = sub.add_parser("test-flow", help="replay today's data at a market time: one smart_bot tick with live prices and Claude research, TEST-marked")
    tf.add_argument("--at", default="10:30")
    sub.add_parser("sources-test", help="check which research sources web search can reach, and how fast")
    sub.add_parser("options-summary", help="print the options_bot account summary")
    sub.add_parser("bot-tick", help="one 15-minute step of smart_bot, the single trading bot (paper)")
    sub.add_parser("angel-check", help="log in to Angel One (data only) and print live option quotes")
    sub.add_parser("bot-summary", help="print the smart_bot account summary")
    sub.add_parser("bot-reflect", help="smart_bot evening review: learn lessons from today (paper)")
    sub.add_parser("fetch-index-history", help="download ~1 year of Nifty 5-minute candles from Angel (read-only) for backtests")
    sub.add_parser("value-run", help="evening step of value_bot (Graham-style long-term paper portfolio)")
    sub.add_parser("kite-login-link", help="send today's Kite login link on Telegram (read-only prices)")
    sub.add_parser("kite-login-poll", help="check Telegram for the Kite login reply and save today's token")
    sub.add_parser("options-check", help="download index data and print what options_bot would see")
    sub.add_parser("telegram-test", help="send the current paper state to Telegram")
    sub.add_parser("premarket", help="morning news check for claude_picks: may cancel queued buys or exit holdings")
    cp = sub.add_parser("compare"); cp.add_argument("--mode", default="paper", choices=["paper", "live"])
    r = sub.add_parser("report"); r.add_argument("--mode", default="paper", choices=["paper", "live"]); r.add_argument("--date")
    k = sub.add_parser("kill"); k.add_argument("--flatten", action="store_true")
    sub.add_parser("unkill")
    rh = sub.add_parser("reset-halt"); rh.add_argument("--mode", required=True, choices=["paper", "live"])
    rh.add_argument("--strategy", required=True, choices=list(STRATEGIES))
    a = p.parse_args(argv)

    s = load_settings(a.env)
    _setup_logging(s)
    if a.cmd == "login":
        from .auth import login; login(s)
    elif a.cmd == "logout":
        from .auth import logout; logout(s)
    else:
        {"daily": cmd_daily, "agent-tick": cmd_agent_tick, "options-tick": cmd_options_tick, "options-summary": cmd_options_summary, "kite-login-link": cmd_kite_login_link, "value-run": cmd_value_run, "bot-tick": cmd_bot_tick, "bot-summary": cmd_bot_summary, "bot-reflect": cmd_bot_reflect, "fetch-index-history": cmd_fetch_index_history, "angel-check": cmd_angel_check, "kite-login-poll": cmd_kite_login_poll, "sources-test": cmd_sources_test, "test-flow": cmd_test_flow, "options-check": cmd_options_check, "demo-buy": cmd_demo_buy, "demo-sell": cmd_demo_sell, "telegram-test": cmd_telegram_test, "premarket": cmd_premarket, "compare": cmd_compare, "universe": cmd_universe, "backtest": cmd_backtest, "fetch": cmd_fetch, "paper": cmd_paper, "live": cmd_live, "report": cmd_report,
         "kill": cmd_kill, "unkill": cmd_unkill, "reset-halt": cmd_reset_halt}[a.cmd](s, a)


if __name__ == "__main__":
    main()
