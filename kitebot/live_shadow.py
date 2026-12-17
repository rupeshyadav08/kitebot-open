"""Practice run of the real-order code: `python -m kitebot.live_shadow`. NO REAL ORDERS ARE POSSIBLE HERE.

The order code runs exactly as it would live, but against sim_broker (a pretend account) at real Angel prices:
  1. it follows smart_bot's paper option trades, read from another folder's state/brain.json (never written)
  2. it makes its own practice trades, one per failure case, so there is a test even on a day without a trade
Records and logs go to ~/.kitebot_shadow/<day>/. One Telegram report at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time as time_mod
from datetime import date, datetime, time
from pathlib import Path

from . import angel_orders as AO
from .sim_broker import SimBroker

CASES = {                                        # name -> (faults, what happens between buy and exit)
    "normal trade": ((), ""),
    "stop-loss already sold, then exit": ((), "stop_filled"),
    "network error while placing the stop (never arrived)": (("stop_lost",), ""),
    "network error while placing the stop (reply lost)": (("stop_no_reply",), ""),
    "stop-loss refused by the broker": (("stop_refused_twice",), ""),
    "only 25 of 65 bought": (("partial_buy",), ""),
    "buy filled while being cancelled": (("fill_during_cancel",), ""),
    "buy never fills": (("buy_never_fills",), ""),
    "login down at exit": ((), "login_down"),
    "reply lost while selling": (("sell_no_reply",), ""),
    "bot's order record lost": ((), "record_lost"),
    "not enough cash": ((), "no_cash"),
    "kill switch on while holding": ((), "kill"),
}


class SlowQuotes:
    """Live quotes, gently: at most one request a second (the paper bot shares Angel's limit), a price is
    reused for 3 seconds, and a refused request is retried."""
    def __init__(self, q, gap: float = 1.0, keep: float = 3.0, clock=time_mod.monotonic, sleep=time_mod.sleep):
        self.q, self.by_key, self.expiry = q, q.by_key, q.expiry
        self.gap, self.keep, self.clock, self.sleep, self.last, self.have = gap, keep, clock, sleep, -1e9, {}

    def prices(self, keys):
        out = {}
        for attempt in range(4):
            t = self.clock()
            out = {k: self.have[k][1] for k in keys if k in self.have and t - self.have[k][0] < self.keep}
            need = [k for k in keys if k not in out]
            if not need or attempt == 3:
                break
            for i in range(0, len(need), 50):
                self.sleep(max(0.0, self.last + self.gap - self.clock()))
                self.last = self.clock()
                got = self.q.prices(need[i:i + 50])
                self.have.update({k: (self.clock(), v) for k, v in got.items()})
                out.update(got)
            if len(keys) > 1 or out:
                break
        return out


class Case:
    def __init__(self, name: str, root: Path, quotes, by_key: dict, k: tuple, sleep=time_mod.sleep):
        self.name, self.k, self.quotes, self.by_key, self.sleep = name, k, quotes, by_key, sleep
        faults, self.event = CASES[name]
        self.dir = root / "".join(c if c.isalnum() else "_" for c in name)
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)
        self.api = SimBroker(quotes, by_key, cash=500.0 if self.event == "no_cash" else 100000.0, faults=faults)
        self.alerts: list[str] = []

    def check(self, now, options: dict, closed=()):
        """One check, with a fresh order object each time, as in the real runs."""
        os.environ["KITEBOT_KILL_FILE"] = str(self.dir / "KILL")
        o = AO.Orders(self.api, self.by_key, self.dir / "live.json", self.dir, live=True, alert=self.alerts.append)
        o.sleep = self.sleep
        o.reconcile(now, options, self.quotes, list(closed), lambda p: self.k)
        return o

    def buy(self, now):
        ask = self.quotes.prices([self.k])[self.k]["ask"]
        self.paper = {"T1": {"stop": round(ask * 0.6, 2), "lots": 1, "opened": now.isoformat(timespec="minutes")}}
        self.check(now, self.paper)
        self.protected = self.api.live_stops() == self.api.net()
        if self.event == "stop_filled":
            self.api.fill_stop()
        elif self.event == "record_lost":
            (self.dir / "live.json").unlink()
            self.check(now, self.paper)
        elif self.event == "kill":
            (self.dir / "KILL").write_text("test\n")
        self.check(now, {"T1": {**self.paper["T1"], "stop": round(ask * 0.62, 2)}})

    def exit(self, now) -> str:
        """'' when everything is right, else what went wrong."""
        bid = self.quotes.prices([self.k])[self.k]["bid"]
        if self.event != "login_down":           # login down: this check never happens and the paper trade is gone
            self.check(now, {}, [{"id": "T1", "exit": bid, "exit_reason": "target"}])
        o = self.check(now, {})
        a, bad = self.api, []
        buys = sum(p["transactiontype"] == "BUY" for p in a.sent)
        if a.min_net < 0:
            bad.append(f"went short {a.min_net}")
        if buys > 1:
            bad.append(f"bought {buys} times")
        if not self.protected:
            bad.append("held without a full stop-loss after the buy check")
        if self.event == "record_lost":          # cannot be sold without a record: must stay protected and be reported
            if a.live_stops() != a.net() or not self.alerts:
                bad.append("not protected or not reported")
        elif a.net() or a.live_stops() or o.state["pos"]:
            bad.append(f"not flat: holds {a.net()}, stops {a.live_stops()}, on record {list(o.state['pos'])}")
        if self.event == "no_cash" and (buys or not self.alerts):
            bad.append("tried to buy without cash, or did not report it")
        return "; ".join(bad)


def pick_contract(quotes, today: date) -> tuple | None:
    """The at-the-money Nifty call of the next expiry."""
    e = quotes.expiry("NIFTY", today)
    ks = [k for k in quotes.by_key if k[0] == "NIFTY" and e and k[1] == e.isoformat()]
    got = quotes.prices(ks)
    best = None
    for k in ks:
        pe = (*k[:3], "PE")
        if k[3] != "CE" or k not in got or pe not in got:
            continue
        gap = abs(got[k]["last"] - got[pe]["last"])
        if 20 < got[k]["ask"] < AO.MAX_ORDER_RS / 70 and (best is None or gap < best[0]):
            best = (gap, k)
    return best[1] if best else None


def run_cases(root, quotes, k, clock, hold: float, sleep=time_mod.sleep) -> dict[str, str]:
    res, cases = {}, []
    for name in CASES:
        c = Case(name, root, quotes, quotes.by_key, k, sleep)
        try:
            c.buy(clock())
            cases.append(c)
        except Exception as e:
            res[name] = f"test could not run: {type(e).__name__}: {str(e)[:80]}"
    time_mod.sleep(hold)
    for c in cases:
        try:
            res[c.name] = c.exit(clock())
        except Exception as e:
            res[c.name] = f"test could not run: {type(e).__name__}: {str(e)[:80]}"
    return res


class Follower:
    """The order code following smart_bot's paper option trades on the pretend account."""
    def __init__(self, root: Path, paper: Path, quotes):
        self.root, self.paper, self.quotes = root / "paper_trades", paper, quotes
        self.root.mkdir(parents=True, exist_ok=True)
        self.alerts, self.errors, self.seen = [], 0, set()
        self.api = SimBroker(quotes, quotes.by_key)
        self.orders = None

    def check(self, now):
        from .kite_quotes import key
        os.environ["KITEBOT_KILL_FILE"] = str(self.root / "KILL")
        try:
            d = json.loads(self.paper.read_text())
        except (OSError, ValueError):            # the paper bot is just writing it: look again next minute
            return
        day = now.date().isoformat()
        opts = {i: p for i, p in d.get("options", {}).items()}
        closed = [t for t in d.get("trades", []) if t.get("type") == "option" and t["closed"][:10] == day]
        self.seen |= {i for i, p in opts.items() if p["opened"][:10] == day}
        if self.orders is None:
            (self.root / "live.json").unlink(missing_ok=True)
            self.orders = AO.Orders(self.api, self.quotes.by_key, self.root / "live.json", self.root, live=True,
                                    alert=self.alerts.append)
        try:
            self.orders.reconcile(now, opts, self.quotes, closed,
                                  lambda p: key(p["underlying"], date.fromisoformat(p["expiry"]), p["strike"], p["kind"]))
        except Exception as e:
            self.errors += 1
            print("follow failed:", type(e).__name__, str(e)[:100])

    def report(self) -> str:
        if not self.seen:
            return "Paper option trades today: none, so nothing to follow."
        st = self.orders.state
        ok = self.api.min_net >= 0 and not self.api.net() and not st["pos"] and not self.errors and not self.alerts
        return (f"{'✅' if ok else '❌'} Followed {len(self.seen)} paper option trade(s): practice result Rs {st['pnl']:+,.0f} "
                f"before charges" + ("" if ok else f", still holds {self.api.net()}, {len(self.alerts)} warnings, {self.errors} errors"))


def report(results: list[tuple[str, dict]], follower: Follower | None) -> str:
    from .notify import esc
    lines = ["🧪 <b>Real-order code: practice run</b>", "<i>Pretend account, real prices. No real orders, no cash used.</i>", ""]
    if follower:
        lines += [esc(follower.report()), ""]
    for when, res in results:
        good = sum(not v for v in res.values())
        lines.append(f"<b>Failure tests at {when}: {good} of {len(res)} passed</b>")
        lines += [f"{'❌' if v else '✅'} {esc(n)}{': ' + esc(v) if v else ''}" for n, v in res.items()]
    if not results:
        lines.append("❌ The failure tests did not run (no prices?).")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper", default=str(Path.home() / "kitebot/state/brain.json"))
    ap.add_argument("--data", default=str(Path.home() / "kitebot/data"))
    ap.add_argument("--once", action="store_true", help="run the failure tests now and stop; no Telegram")
    a = ap.parse_args()
    for v in ("ANGEL_LIVE_ORDERS", "ANGEL_TRADE_API_KEY"):      # belt and braces: the real path needs both
        os.environ.pop(v, None)
    from .angel_quotes import Quotes, _instruments, _login
    from .markets import now_ist
    from .notify import send
    from .options_bot import NSE_HOLIDAYS
    clock = lambda: now_ist().replace(tzinfo=None, microsecond=0)
    if not a.once and (clock().date() in NSE_HOLIDAYS or clock().weekday() >= 5):
        print("market closed today"); return
    root = Path.home() / ".kitebot_shadow" / clock().date().isoformat()
    data = Path(a.data)
    cached = data / f"angel_nfo_{clock().date().isoformat()}.json"
    rows = json.loads(cached.read_text()) if cached.exists() else _instruments(root, clock().date())
    for attempt in range(5):
        try:
            quotes = SlowQuotes(Quotes(_login(os.environ["ANGEL_API_KEY"]), rows))
            break
        except Exception as e:
            print("login failed:", type(e).__name__)
            time_mod.sleep(60)
    else:
        if not a.once:
            send("🧪 Practice run of the real-order code could not start: Angel login failed. No real orders involved.")
        return
    if a.once:
        print(report([(f"{clock():%H:%M}", run_cases(root / "once", quotes, pick_contract(quotes, clock().date()), clock, 5,
                                                     lambda s: time_mod.sleep(min(s, 0.3))))], None))
        return
    follower, results, due = Follower(root, Path(a.paper), quotes), [], [time(9, 53), time(13, 8)]   # between the paper bot's checks
    while clock().time() < time(15, 20):
        try:
            follower.check(clock())
            if due and clock().time() >= due[0]:
                due.pop(0)
                at = f"{clock():%H:%M}"
                k = pick_contract(quotes, clock().date())
                if k:
                    res = run_cases(root / at.replace(":", ""), quotes, k, clock, 60, lambda s: time_mod.sleep(min(s, 0.3)))
                    results.append((at, res))
                    print(at, k, json.dumps(res))
        except Exception as e:
            print("shadow loop:", type(e).__name__, str(e)[:100])
        time_mod.sleep(60)
    text = report(results, follower)
    (root / "report.txt").write_text(text)
    print(text)
    send(text)


if __name__ == "__main__":
    main()
