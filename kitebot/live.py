"""Live trading through Kite Connect, with hard risk controls.

Safety design:
- Refuses to start unless LIVE_TRADING_ENABLED=true in .env AND --confirm-live is passed.
- Trades a VIRTUAL capital of STARTING_CAPITAL (+ realised P&L), never your whole account balance.
- Only LIMIT orders (marketable, LIMIT_BUFFER_PCT through the last price). MARKET orders are used only
  for an emergency flatten, and then with market_protection (required for API market orders).
- Every entry passes RiskManager.size_entry (per-trade loss incl. charges, daily loss room, max positions,
  max orders/day, MAX_ORDER_VALUE_INR). Every entry immediately gets a broker-side stop:
  CNC -> GTT (OCO if there is a target), MIS -> SL order. So a crash of this program still leaves a stop.
- Kill switch file (state/KILL_SWITCH) blocks all new orders; `kitebot kill --flatten` also closes positions.
- Orders are throttled (<= ~3/sec), far below the 10 orders/sec exchange threshold for unregistered algos.
"""
from __future__ import annotations

import json
import logging
import time as _time
from dataclasses import asdict
from datetime import datetime, timedelta

import pandas as pd

from . import data as D
from .charges import round_trip
from .journal import Journal
from .markets import MIS_SQUARE_OFF, is_market_open, now_ist, round_tick
from .risk import RiskManager
from .strategies import Entry, Exit, Position

log = logging.getLogger(__name__)
TAG = "kitebot"


class LiveTrader:
    def __init__(self, settings, strategy, kite):
        if not settings.live_enabled:
            raise SystemExit("Live trading disabled. Set LIVE_TRADING_ENABLED=true in .env (and pass --confirm-live).")
        self.s, self.strategy, self.kite = settings, strategy, kite
        self.state_path = settings.state_dir / f"live_{strategy.name}.json"
        self.risk = RiskManager(settings.risk, settings.state_dir / f"live_{strategy.name}_risk.json",
                                settings.kill_file, strategy.product, settings.etf_tax_rates)
        self.j = Journal(settings.state_dir / "journal.db", "live", strategy.name)
        self.buf = settings.limit_buffer_pct / 100
        self.st = {"realized": 0.0, "positions": {}, "pending_entries": {}, "pending_exits": {}, "last_bar": None}
        if self.state_path.exists():
            self.st.update(json.loads(self.state_path.read_text()))

    # ---------- plumbing ----------
    def save(self):
        self.state_path.write_text(json.dumps(self.st, indent=2, default=str))

    def _variety(self):
        return self.kite.VARIETY_REGULAR if is_market_open() else self.kite.VARIETY_AMO

    def _place(self, **kw):
        _time.sleep(0.35)  # throttle
        kw.setdefault("exchange", self.kite.EXCHANGE_NSE)
        kw.setdefault("tag", TAG)
        oid = self.kite.place_order(**kw)
        self.risk.on_order()
        self.j.order(oid, kw["tradingsymbol"], kw["transaction_type"], kw["quantity"], kw.get("price"),
                     kw["order_type"], kw["variety"], "PLACED")
        log.info("ORDER %s %s", oid, {k: v for k, v in kw.items()})
        return oid

    def _status(self, oid):
        hist = self.kite.order_history(oid)
        return hist[-1] if hist else {}

    def _last_price(self, symbol, hist):
        try:
            return float(self.kite.ltp([f"NSE:{symbol}"])[f"NSE:{symbol}"]["last_price"])  # needs Connect plan
        except Exception:
            return float(hist[symbol]["close"].iloc[-1])

    def equity(self, prices) -> float:
        unreal = sum(p["side"] * p["qty"] * (prices.get(s, p["entry_price"]) - p["entry_price"])
                     for s, p in self.st["positions"].items())
        return self.s.risk.starting_capital + self.st["realized"] + unreal

    def buying_power(self, prices) -> float:
        try:
            broker_cash = float(self.kite.margins("equity")["available"]["live_balance"])
        except Exception:
            broker_cash = 0.0
        in_use = sum(p["qty"] * p["entry_price"] for p in self.st["positions"].values())
        virtual = self.equity(prices) - in_use
        if self.strategy.product == "MIS":
            virtual = self.equity(prices) * self.s.risk.max_position_value_pct / 100 - in_use
        return max(0.0, min(broker_cash, virtual))

    # ---------- protection ----------
    def _protect(self, sym, p):
        side_out = "SELL" if p["side"] == 1 else "BUY"
        stop = p["stop"]
        if p["product"] == "CNC":
            legs = [{"transaction_type": side_out, "quantity": p["qty"], "product": "CNC", "order_type": "LIMIT",
                     "price": round_tick(stop * (1 - self.buf))}]
            if p.get("target"):
                legs.append({**legs[0], "price": round_tick(p["target"])})
                gid = self.kite.place_gtt(self.kite.GTT_TYPE_OCO, sym, "NSE", [round_tick(stop), round_tick(p["target"])],
                                          p["entry_price"], legs)
            else:
                gid = self.kite.place_gtt(self.kite.GTT_TYPE_SINGLE, sym, "NSE", [round_tick(stop)], p["entry_price"], legs)
            p["gtt_id"] = gid["trigger_id"] if isinstance(gid, dict) else gid
        else:
            limit = stop * (1 - self.buf) if p["side"] == 1 else stop * (1 + self.buf)
            p["stop_order_id"] = self._place(variety=self.kite.VARIETY_REGULAR, tradingsymbol=sym,
                                             transaction_type=side_out, quantity=p["qty"], product="MIS",
                                             order_type=self.kite.ORDER_TYPE_SL, trigger_price=round_tick(stop),
                                             price=round_tick(limit))
        log.info("PROTECT %s stop %.2f", sym, stop)

    def _unprotect(self, p):
        try:
            if p.get("gtt_id"):
                self.kite.delete_gtt(p["gtt_id"])
            if p.get("stop_order_id"):
                self.kite.cancel_order(self.kite.VARIETY_REGULAR, p["stop_order_id"])
        except Exception as e:
            log.warning("could not remove protective order: %s", e)

    # ---------- sync with broker ----------
    def _record_close(self, sym, price, reason):
        p = self.st["positions"].pop(sym)
        gross = p["side"] * p["qty"] * (price - p["entry_price"])
        ch = round_trip(p["qty"] * p["entry_price"], p["qty"] * price, p["product"], sym, self.s.etf_tax_rates).total
        net = gross - ch
        self.st["realized"] += net

        class T: pass
        t = T()
        t.symbol, t.side, t.qty, t.entry_time, t.exit_time = sym, p["side"], p["qty"], p["entry_time"], datetime.now()
        t.entry_price, t.exit_price, t.gross, t.charges, t.net, t.reason = p["entry_price"], price, gross, ch, net, reason
        self.j.trade(t)
        log.info("CLOSED %s @ %.2f net Rs %.2f (%s)", sym, price, net, reason)

    def sync(self):
        for oid, e in list(self.st["pending_entries"].items()):
            o = self._status(oid)
            if o.get("status") == "COMPLETE":
                p = {"side": 1 if e["side"] == "BUY" else -1, "qty": int(o["filled_quantity"]),
                     "entry_price": float(o["average_price"]), "entry_time": str(datetime.now()), "stop": e["stop"],
                     "target": e.get("target"), "max_hold_bars": e.get("max_hold_bars"), "bars_held": 0,
                     "product": self.strategy.product}
                self.st["positions"][e["symbol"]] = p
                self._protect(e["symbol"], p)
                del self.st["pending_entries"][oid]
            elif o.get("status") in ("REJECTED", "CANCELLED"):
                log.warning("entry %s %s: %s", oid, o.get("status"), o.get("status_message"))
                del self.st["pending_entries"][oid]
        for oid, sym in list(self.st["pending_exits"].items()):
            o = self._status(oid)
            if o.get("status") == "COMPLETE" and sym in self.st["positions"]:
                self._record_close(sym, float(o["average_price"]), "exit")
                del self.st["pending_exits"][oid]
            elif o.get("status") in ("REJECTED", "CANCELLED"):
                log.error("EXIT ORDER %s %s for %s: %s. Protective stop was removed; re-protecting.",
                          oid, o.get("status"), sym, o.get("status_message"))
                del self.st["pending_exits"][oid]
                if sym in self.st["positions"]:
                    self._protect(sym, self.st["positions"][sym])
        # stops/targets that fired at the broker
        for sym, p in list(self.st["positions"].items()):
            if sym in self.st["pending_exits"].values():
                continue
            if p.get("stop_order_id"):
                o = self._status(p["stop_order_id"])
                if o.get("status") == "COMPLETE":
                    self._record_close(sym, float(o["average_price"]), "stop")
            elif p.get("gtt_id"):
                g = self.kite.get_gtt(p["gtt_id"])
                if g.get("status") == "triggered":
                    price = p["stop"]
                    try:
                        res = g["orders"][0]["result"]["order_result"]["order_id"]
                        price = float(self._status(res).get("average_price") or price)
                    except Exception:
                        pass
                    self._record_close(sym, price, "gtt triggered")

    # ---------- actions ----------
    def exit(self, sym, ref_price, reason, emergency=False):
        p = self.st["positions"].get(sym)
        if not p or sym in self.st["pending_exits"].values():
            return
        self._unprotect(p)
        side_out = "SELL" if p["side"] == 1 else "BUY"
        if emergency and is_market_open():
            oid = self._place(variety=self.kite.VARIETY_REGULAR, tradingsymbol=sym, transaction_type=side_out,
                              quantity=p["qty"], product=p["product"], order_type=self.kite.ORDER_TYPE_MARKET,
                              market_protection=self.kite.MARKET_PROTECTION_AUTO)
        else:
            px = ref_price * (1 - self.buf) if p["side"] == 1 else ref_price * (1 + self.buf)
            oid = self._place(variety=self._variety(), tradingsymbol=sym, transaction_type=side_out,
                              quantity=p["qty"], product=p["product"], order_type=self.kite.ORDER_TYPE_LIMIT,
                              price=round_tick(px))
        self.st["pending_exits"][oid] = sym
        self.j.signal(sym, "EXIT", ref_price, note=reason)

    def enter(self, e: Entry, prices):
        if e.symbol not in self.strategy.symbols:
            log.error("refusing entry for %s: not in strategy allowlist", e.symbol)
            return
        if e.symbol in self.st["positions"] or any(x["symbol"] == e.symbol for x in self.st["pending_entries"].values()):
            return
        n_open = len(self.st["positions"]) + len(self.st["pending_entries"])
        qty, why = self.risk.size_entry(e.symbol, e.ref_price, e.stop, self.equity(prices), self.buying_power(prices),
                                        n_open, self.strategy.product)
        self.j.signal(e.symbol, "ENTRY", e.ref_price, e.stop, e.target, qty, f"{e.reason}; sizing: {why}")
        if qty <= 0:
            log.warning("entry blocked for %s: %s", e.symbol, why)
            return
        px = e.ref_price * (1 + self.buf) if e.side == "BUY" else e.ref_price * (1 - self.buf)
        if qty * px > self.s.risk.max_order_value_inr:
            log.error("refusing order: value %.2f > MAX_ORDER_VALUE_INR", qty * px)
            return
        oid = self._place(variety=self._variety(), tradingsymbol=e.symbol, transaction_type=e.side, quantity=qty,
                          product=self.strategy.product, order_type=self.kite.ORDER_TYPE_LIMIT, price=round_tick(px))
        self.st["pending_entries"][oid] = {"symbol": e.symbol, "side": e.side, "stop": e.stop, "target": e.target,
                                          "max_hold_bars": e.max_hold_bars}

    def flatten(self, reason, prices=None, emergency=True):
        prices = prices or {}
        for oid in list(self.st["pending_entries"]):
            try:
                self.kite.cancel_order(self._variety(), oid)
            except Exception as ex:
                log.warning("cancel %s failed: %s", oid, ex)
            self.st["pending_entries"].pop(oid, None)
        for sym, p in list(self.st["positions"].items()):
            self.exit(sym, prices.get(sym, p["entry_price"]), reason, emergency=emergency)
        self.save()

    # ---------- one cycle ----------
    def run_once(self, hist: dict[str, pd.DataFrame] | None = None):
        tf = self.strategy.timeframe
        if hist is None:
            start = (datetime.now() - timedelta(days=700)).strftime("%Y-%m-%d") if tf == "day" else None
            hist = D.load(self.s, self.strategy.symbols, tf, start=start, kite=self.kite)
        hist = {s: D.drop_incomplete_bar(df, tf) for s, df in hist.items()}
        hist = self.strategy.prepare(hist)
        self.sync()
        prices = {s: self._last_price(s, hist) for s in self.strategy.symbols}
        eq = self.equity(prices)
        self.risk.on_new_day(now_ist().date(), eq)
        self.j.equity(eq, self.buying_power(prices))
        breach = self.risk.update_equity(eq)
        if breach:
            self.flatten(f"risk: {breach}", prices)
            return
        if self.risk.kill_switch_on():
            log.warning("kill switch on: managing existing stops only, no new orders")
            self.save()
            return
        if self.strategy.product == "MIS" and now_ist().time() >= MIS_SQUARE_OFF:
            self.flatten("MIS time square-off", prices, emergency=False)
            return
        t = max(df.index[-1] for df in hist.values())
        if self.st["last_bar"] == str(t):
            self.save()
            return  # nothing new
        self.st["last_bar"] = str(t)
        positions = {}
        for s, p in self.st["positions"].items():
            p["bars_held"] = p.get("bars_held", 0) + 1
            positions[s] = Position(s, p["side"], p["qty"], p["entry_price"], pd.Timestamp(p["entry_time"]),
                                    p["stop"], p.get("target"), p.get("max_hold_bars"), p["bars_held"], p["product"])
            if p.get("max_hold_bars") and p["bars_held"] >= p["max_hold_bars"]:
                self.exit(s, prices[s], "max hold")
        if self.risk.blocked_reason():
            self.save()
            return
        sigs = self.strategy.on_bar(t, {s: df.loc[:t] for s, df in hist.items()}, positions)
        for sg in [x for x in sigs if isinstance(x, Exit)]:
            self.exit(sg.symbol, prices[sg.symbol], sg.reason)
        for sg in [x for x in sigs if isinstance(x, Entry)]:
            self.enter(sg, prices)
        self.save()


def live_loop(trader: LiveTrader, every_sec=30):
    print("LIVE loop running. Ctrl+C stops the program (broker-side stops stay in place).")
    while True:
        if is_market_open():
            try:
                trader.run_once()
            except Exception as e:
                log.exception("live cycle failed: %s", e)
        _time.sleep(every_sec)
