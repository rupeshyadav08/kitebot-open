"""Real-money order layer for smart_bot's Nifty option trades on Angel One SmartAPI.

OFF BY DEFAULT. Nothing here sends an order unless ALL of these hold:
  - ANGEL_LIVE_ORDERS=true in ~/.kitebot.env (typed by you, on your own machine only)
  - ANGEL_TRADE_API_KEY is set: a SmartAPI *trading* app key registered with the VM's static IP
    (SEBI/NSE rule from 1 Apr 2026: API orders only from a registered static IP)
  - no kill-switch file (~/.kitebot_KILL, or KITEBOT_KILL_FILE) exists
Otherwise it runs in DRY-RUN: every order it WOULD send is logged to reports/live_orders/<day>.jsonl,
so the paper bot "shadows" real orders and the order logic can be checked before any money moves.

How it works (reconcile, once per tick and in the 5-minute watch):
  paper position opened  -> LIMIT buy (no market orders: banned for API algos) a little above the ask,
                            then a STOPLOSS_LIMIT sell resting at the exchange at the paper stop
  paper stop raised      -> modify the resting stop order (profit lock)
  paper position closed  -> cancel the resting stop, then LIMIT sell a little below the bid

Safety rules (the broker, not our own file, is the truth):
  - the record is saved BEFORE each order is sent, and every order carries a tag, so an order whose
    reply was lost is found again in the order book and never sent twice
  - nothing is bought unless the order book and positions can be read and show no such contract
  - a sell is sent only after the stop is confirmed finished, and never for more than the broker says
    we hold, so the bot cannot end up short
  - a position stays on record until the broker confirms it is sold; anything unfinished is retried on
    the next check and reported on Telegram
  - the kill switch blocks BUYS only: exits and stops always work
Hard limits: Nifty options only, max MAX_LOTS lots, max order value, daily loss stop (kill switch file
is written when hit, so no new buys until you remove it). The loss stop acts after a loss: one trade
can lose more than the limit.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
import time as _time

TICK = 0.05
SLIP = float(os.environ.get("LIVE_LIMIT_SLIP_PCT", "1.5")) / 100      # limit price this far through the quote
SL_GAP = float(os.environ.get("LIVE_SL_GAP_PCT", "5")) / 100          # stop-limit price this far below trigger
MAX_LOTS = int(os.environ.get("LIVE_MAX_LOTS", "1"))
MAX_ORDER_RS = float(os.environ.get("LIVE_MAX_ORDER_RS", "20000"))
DAILY_LOSS_RS = float(os.environ.get("LIVE_DAILY_LOSS_RS", "4000"))


def tick(x: float) -> float:
    return max(TICK, round(round(x / TICK) * TICK, 2))


def kill_file() -> Path:
    return Path(os.environ.get("KITEBOT_KILL_FILE", str(Path.home() / ".kitebot_KILL")))


def live_configured() -> bool:
    """Real orders are switched on. The kill switch is separate: it blocks buys, never exits."""
    return os.environ.get("ANGEL_LIVE_ORDERS", "").lower() == "true" and bool(os.environ.get("ANGEL_TRADE_API_KEY"))


def live_enabled() -> bool:
    return live_configured() and not kill_file().exists()


LATE_MIN = int(os.environ.get("LIVE_LATE_MIN", "10"))          # never buy for a paper trade older than this
DONE = ("complete", "cancelled", "canceled", "rejected")       # an order in one of these can no longer fill


class BrokerDown(Exception):
    """The broker's answer could not be read, so nothing may be assumed."""


class Orders:
    def __init__(self, api, by_key: dict, state_path: Path, log_dir: Path, live: bool | None = None, lot: int = 65,
                 alert=None):
        self.api, self.by_key, self.state_path, self.log_dir = api, by_key, Path(state_path), Path(log_dir)
        self.live = live_enabled() if live is None else live
        self.lot = lot
        self.alert_fn = alert
        self.sleep = _time.sleep
        self.quotes = None
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        for k, v in (("pos", {}), ("day", ""), ("pnl", 0.0), ("done", []), ("n", 0)):
            self.state.setdefault(k, v)

    # ---------- low level ----------
    def _log(self, now: datetime, what: str, **kw):
        self.log_dir.mkdir(parents=True, exist_ok=True)
        rec = {"t": now.isoformat(timespec="seconds"), "live": self.live, "what": what, **kw}
        with open(self.log_dir / f"{now.date().isoformat()}.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    def _alert(self, now, text: str):
        self._log(now, "ALERT", text=text)
        print(f"  [live] {text}")
        if self.live and self.alert_fn:
            try:
                self.alert_fn(text)
            except Exception:                    # a failed message must never stop an exit
                pass

    def _save(self):
        """Write to a temporary file, then swap it in, so a crash cannot leave half a record."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            f.write(json.dumps(self.state, indent=1))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    def _kill(self, now, why: str):
        kill_file().write_text(f"{why} {now.isoformat()}\n")
        self._log(now, "kill switch written", why=why)

    def _params(self, k: tuple, side: str, qty: int, price: float, trigger: float | None = None, tag: str = "") -> dict:
        r = self.by_key[k]
        p = {"variety": "STOPLOSS" if trigger else "NORMAL", "tradingsymbol": r["symbol"], "symboltoken": str(r["token"]),
             "transactiontype": side, "exchange": "NFO", "ordertype": "STOPLOSS_LIMIT" if trigger else "LIMIT",
             "producttype": "INTRADAY", "duration": "DAY", "price": f"{tick(price):.2f}", "quantity": str(qty)}
        if trigger:
            p["triggerprice"] = f"{tick(trigger):.2f}"
        if tag:
            p["ordertag"] = tag
        return p

    # ---------- what the broker says ----------
    def _read(self, call: str) -> list[dict]:
        for i in range(3):
            try:
                r = getattr(self.api, call)()
                if isinstance(r, dict) and r.get("status", True):
                    return r.get("data") or []
            except Exception:
                pass
            if i < 2:
                self.sleep(2)
        raise BrokerDown(call)

    def _order(self, oid: str | None, tag: str | None) -> dict | None:
        """Our order from the order book, by id or (when the reply was lost) by tag."""
        for o in self._read("orderBook"):
            if (oid and str(o.get("orderid")) == str(oid)) or (tag and o.get("ordertag") == tag):
                st = str(o.get("status") or o.get("orderstatus") or "").lower()
                want = int(float(o.get("quantity") or 0))
                filled = int(float(o.get("filledshares") or 0))
                return {"id": str(o.get("orderid")), "status": st, "avg": float(o.get("averageprice") or 0),
                        "filled": filled or (want if st == "complete" else 0)}
        return None

    def _net(self, k: tuple) -> int:
        tok = str(self.by_key[k]["token"])
        return sum(int(float(x.get("netqty") or 0)) for x in self._read("position") if str(x.get("symboltoken")) == tok)

    def _book_net(self, k: tuple) -> int:
        """Bought minus sold today in this contract, from the order book (also orders typed in the Angel app)."""
        sym, n = self.by_key[k]["symbol"], 0
        for o in self._read("orderBook"):
            if o.get("tradingsymbol") == sym:
                f = int(float(o.get("filledshares") or 0))
                n += f if str(o.get("transactiontype")).upper() == "BUY" else -f
        return n

    def _tag(self, leg: str) -> str:
        self.state["n"] += 1
        return f"kb{self.state['day'][5:].replace('-', '')}{leg}{self.state['n']}{_time.time_ns() // 1000000 % 1000000}"[:20]

    def _send(self, now, what: str, params: dict) -> dict | None:
        """Send one order. Returns {'id', 'status', ...}; None = the broker did not accept it.
        Raises BrokerDown when we cannot tell (the caller keeps the record and looks again later)."""
        self._log(now, what, params=params)
        if not self.live:
            return {"id": f"DRY-{what}-{now:%H%M%S}", "status": "", "filled": 0, "avg": 0.0}
        oid, lost = None, False
        try:
            oid = self.api.placeOrder(params)
        except Exception as e:
            lost = True
            self._log(now, what + ": no reply", error=type(e).__name__)
        self._log(now, what + " sent", orderid=oid)
        for i in range(3):
            o = self._order(oid, params.get("ordertag"))
            if o:
                return o
            self.sleep(2)
        if lost or oid:
            raise BrokerDown(f"{what}: order not in the book yet")
        return None

    def _settle(self, oid, tag, tries: int = 6) -> dict | None:
        """Wait until an order is finished (filled, cancelled or rejected); returns its last known state."""
        o = None
        for i in range(tries):
            o = self._order(oid, tag)
            if o and o["status"] in DONE:
                return o
            if i < tries - 1:
                self.sleep(3)
        return o

    def _cancel(self, now, oid: str, variety: str) -> dict | None:
        """Cancel and confirm. The order may have filled in the meantime: the returned state says so."""
        self._log(now, "cancel", orderid=oid)
        try:
            self.api.cancelOrder(oid, variety)
        except Exception as e:
            self._log(now, "cancel: no reply", error=type(e).__name__)
        return self._settle(oid, None, tries=4)

    # ---------- buy ----------
    def open(self, now, pid: str, k: tuple, lots: int, ask: float, stop: float) -> bool:
        if k[0] != "NIFTY" or k not in self.by_key:
            self._log(now, "refused", pid=pid, why="Nifty options only / unknown contract"); return False
        lots = min(lots, MAX_LOTS)
        qty = lots * self.lot
        px = tick(ask * (1 + SLIP))
        if qty * px > MAX_ORDER_RS:
            self._log(now, "refused", pid=pid, why=f"order Rs {qty * px:,.0f} over the Rs {MAX_ORDER_RS:,.0f} cap"); return False
        if self.halted():
            self._log(now, "refused", pid=pid, why="kill switch / daily loss stop"); return False
        if self.live:
            why = self._not_safe_to_buy(k, qty * px)
            if why:
                self._give_up(now, pid, f"did not buy {self.by_key[k]['symbol']}: {why}"); return False
        p = {"k": list(k), "phase": "buying", "want": qty, "qty": 0, "buy_px": px, "buy_id": None, "buy_tag": self._tag("B"),
             "stop": stop, "stop_id": None, "stop_tag": None, "sell_id": None, "sell_tag": None, "sold": 0, "got": 0.0}
        self.state["pos"][pid] = p
        self._save()                             # on record BEFORE the order goes out
        o = self._send(now, "buy", self._params(k, "BUY", qty, px, tag=p["buy_tag"]))
        if not self.live:
            p.update(phase="open", qty=qty, buy_id=o["id"])
            p["stop_id"] = self._send(now, "stop", self._params(k, "SELL", qty, stop * (1 - SL_GAP), trigger=stop))["id"]
            self._save()
            return True
        if o:
            p["buy_id"] = o["id"]
            self._save()
        return self._after_buy(now, pid, o)

    def _not_safe_to_buy(self, k, cost: float) -> str | None:
        sym = self.by_key[k]["symbol"]
        if any(o.get("tradingsymbol") == sym and str(o.get("status") or "").lower() not in DONE for o in self._read("orderBook")):
            return "Angel already has an open order in it"
        if self._net(k):
            return "Angel already shows a position in it that the bot has no record of. Please check it in the Angel app"
        try:
            cash = float(((self.api.rmsLimit() or {}).get("data") or {}).get("availablecash"))
        except Exception:
            raise BrokerDown("rmsLimit")
        return f"needs about Rs {cost:,.0f}, Angel shows Rs {cash:,.0f} available" if cash < cost * 1.01 else None

    def _give_up(self, now, pid: str, text: str):
        """One message, and no more tries for this trade today."""
        self.state["pos"].pop(pid, None)
        if pid not in self.state["done"]:
            self.state["done"].append(pid)
        self._save()
        self._alert(now, text)

    def _after_buy(self, now, pid: str, o: dict | None) -> bool:
        p = self.state["pos"][pid]
        sym = self.by_key[tuple(p["k"])]["symbol"]
        if o and o["status"] not in DONE:
            o = self._settle(o["id"], None) or o
            if o["status"] not in DONE:
                o = self._cancel(now, o["id"], "NORMAL") or o
        if o is None or (o["status"] in DONE and not o["filled"]):
            self._give_up(now, pid, f"buy of {sym} {(o or {}).get('status') or 'not accepted'}: no position, not retried today")
            return False
        p["qty"] = o["filled"]                   # what we really own, also after a part fill
        p["buy_px"] = o["avg"] or p["buy_px"]
        if o["status"] in DONE:
            p["phase"] = "open"
        self._save()
        if not p["qty"]:
            self._alert(now, f"buy of {sym} could not be cancelled yet; checking again at the next check")
            return False
        if p["qty"] < p["want"]:
            self._alert(now, f"bought only {p['qty']} of {p['want']} {sym}")
        return self._protect(now, pid)

    # ---------- stop ----------
    def _protect(self, now, pid: str) -> bool:
        """Make sure a stop rests at the exchange for everything we own; if it can't, sell at once."""
        p = self.state["pos"][pid]
        k = tuple(p["k"])
        for attempt in range(2):
            p["stop_id"], p["stop_tag"] = None, self._tag("S")
            self._save()
            try:
                o = self._send(now, "stop", self._params(k, "SELL", p["qty"], p["stop"] * (1 - SL_GAP), trigger=p["stop"], tag=p["stop_tag"]))
            except BrokerDown:
                self.sleep(5)
                o = self._order(None, p["stop_tag"])          # still unreadable: raises, the next check goes on from here
                if o is None:                                 # never arrived; watch for it in case it shows up late
                    p.setdefault("stray", []).append(p["stop_tag"])
            if o and o["status"] not in ("rejected", "cancelled", "canceled"):
                p["stop_id"], p["stop_qty"] = o["id"], p["qty"]
                self._save()
                return True
        p.update(stop_id=None, stop_tag=None)
        self._kill(now, "stop order refused")
        self._alert(now, f"Angel refused the stop-loss for {self.by_key[k]['symbol']}: selling now, new buys are blocked")
        self.close(now, pid, self._bid(k) or p["buy_px"])
        return False

    def _bid(self, k: tuple) -> float:
        return (((self.quotes.prices([k]) or {}).get(k) if self.quotes else None) or {}).get("bid") or 0.0

    def move_stop(self, now, pid: str, new_stop: float):
        p = self.state["pos"].get(pid)
        if not p or tick(new_stop) <= tick(p["stop"]):
            return
        params = self._params(tuple(p["k"]), "SELL", p["qty"], new_stop * (1 - SL_GAP), trigger=new_stop)
        params["orderid"] = p["stop_id"]
        self._log(now, "modify stop", params=params)
        if self.live:
            try:
                r = self.api.modifyOrder(params)
                ok = not (isinstance(r, dict) and r.get("status") is False)
            except Exception:
                ok = False
            if not ok:                           # keep the old value, so the next check tries again
                self._alert(now, f"could not raise the stop to {tick(new_stop):.2f}; the old stop {tick(p['stop']):.2f} still rests")
                return
        p["stop"] = new_stop
        self._save()

    # ---------- sell ----------
    def _finish(self, now, pid: str, note: str = ""):
        p = self.state["pos"].pop(pid)
        pnl = round(p["got"] - p["buy_px"] * p["qty"], 2)
        self.state["pnl"] = round(self.state["pnl"] + pnl, 2)
        if pid not in self.state["done"]:
            self.state["done"].append(pid)
        self._log(now, "flat", pid=pid, pnl=pnl, note=note)
        if self.state["pnl"] <= -DAILY_LOSS_RS:
            self._kill(now, f"daily loss stop hit: Rs {self.state['pnl']:,.0f}")
            self._alert(now, f"daily loss stop hit (Rs {self.state['pnl']:,.0f}): no new buys until the kill file is removed")
        self._save()

    def _count(self, p: dict, o: dict | None, fallback: float, leg: str):
        """Book a finished sell order once, then forget it."""
        if o:
            p["sold"] += o["filled"]
            p["got"] = round(p["got"] + o["filled"] * (o["avg"] or fallback), 2)
        p[leg + "_id"] = p[leg + "_tag"] = None
        self._save()

    def close(self, now, pid: str, bid: float, exit_px: float | None = None, why: str = "") -> bool:
        """Sell what we hold. True only when the broker confirms nothing is left."""
        p = self.state["pos"].get(pid)
        if not p:
            return True
        k = tuple(p["k"])
        sym = self.by_key[k]["symbol"]
        if p["phase"] != "closing":
            self._log(now, "close", pid=pid, why=why, stop_order=p["stop_id"])
        if not self.live:
            if not why.startswith("stop"):
                self._send(now, "sell", self._params(k, "SELL", p["qty"], bid * (1 - SLIP)))
            p["got"] = (exit_px or bid) * p["qty"]
            self._finish(now, pid)
            return True
        p["phase"] = "closing"
        self._save()
        # 1. earlier orders first: a stop or sell that is still alive could fill as well
        for leg, variety in (("stop", "STOPLOSS"), ("sell", "NORMAL")):
            if not (p[leg + "_id"] or p[leg + "_tag"]):
                continue
            o = self._order(p[leg + "_id"], p[leg + "_tag"])
            if o and o["status"] not in DONE:
                o = self._cancel(now, o["id"], variety) or o
                if o["status"] not in DONE:
                    self._alert(now, f"could not cancel the old {leg} order for {sym}; not selling twice, trying again at the next check")
                    return False
            self._count(p, o, p["stop"] if leg == "stop" else bid, leg)
        # 2. sell the rest, a little lower each time
        for attempt in range(3):
            left = p["qty"] - p["sold"]
            if left <= 0:
                self._finish(now, pid, why)
                return True
            net = self._net(k)
            for _ in range(3):
                if net >= left:
                    break
                self.sleep(3)
                net = self._net(k)
            if net <= 0 and self._book_net(k) > 0:
                self._alert(now, f"Angel's position list and order book disagree on {sym}; please check the Angel app. Trying again at the next check")
                return False
            if net <= 0:
                p["got"] += left * bid
                self._alert(now, f"Angel shows no {sym} left to sell (sold outside the bot?); nothing sent, profit is an estimate")
                self._finish(now, pid, "no position at broker")
                return True
            if attempt:
                bid = self._bid(k) or bid
            p["sell_id"], p["sell_tag"] = None, self._tag("X")
            self._save()
            o = self._send(now, "sell", self._params(k, "SELL", min(left, net), bid * (1 - SLIP * (1 + attempt)), tag=p["sell_tag"]))
            if o:
                p["sell_id"] = o["id"]
                self._save()
                if o["status"] not in DONE:
                    o = self._settle(o["id"], None) or o
                if o["status"] not in DONE:
                    o = self._cancel(now, o["id"], "NORMAL") or o
                if o["status"] not in DONE:
                    break
            self._count(p, o, bid, "sell")
        if p["qty"] - p["sold"] <= 0 and not p["sell_id"]:
            self._finish(now, pid, why)
            return True
        self._alert(now, f"NOT SOLD YET: {p['qty'] - p['sold']} {sym}. Trying again at the next check; you can also sell it in the Angel app")
        return False

    def halted(self) -> bool:
        return kill_file().exists() or self.state.get("pnl", 0.0) <= -DAILY_LOSS_RS

    def new_day(self, now):
        if self.state.get("day") != now.date().isoformat():
            self.state.update(day=now.date().isoformat(), pnl=0.0, done=[])
            self._save()

    # ---------- reconcile against the paper book ----------
    def _sync(self, now, pid: str, quotes):
        """Bring one recorded position in line with what really happened at the broker."""
        p = self.state["pos"][pid]
        k = tuple(p["k"])
        if p["phase"] == "buying":
            o = self._order(p["buy_id"], p["buy_tag"])
            if o:
                p["buy_id"] = o["id"]
                p["qty"] = max(p["qty"], o["filled"])
            if p["stop_id"]:                     # a part was already protected: replace that stop by one for all of it
                s = self._cancel(now, p["stop_id"], "STOPLOSS")
                if s and s["status"] in DONE and not s["filled"]:
                    self._after_buy(now, pid, o)
                else:
                    p["phase"] = "closing"
                    self._save()
                return
            self._after_buy(now, pid, o)
            return
        for tag in list(p.get("stray", [])):     # a stop we thought was lost showed up after all
            o = self._order(None, tag)
            if o:
                if o["status"] not in DONE:
                    o = self._cancel(now, o["id"], "STOPLOSS") or o
                if o["status"] in DONE:
                    p["stray"].remove(tag)
                    p["sold"] += o["filled"]
                    p["got"] += o["filled"] * (o["avg"] or p["stop"])
                    if o["filled"]:
                        p["phase"] = "closing"
                    self._save()
        if p["phase"] != "open":
            return
        o = self._order(p["stop_id"], p["stop_tag"])
        if o and o["status"] == "complete":
            self._log(now, "stop filled at exchange", pid=pid)
            self._count(p, o, p["stop"], "stop")
            self._finish(now, pid, "stop")
        elif o is None or o["status"] in DONE:
            if o and o["filled"]:
                p["phase"] = "closing"           # partly stopped out: sell the rest
                self._save()
            else:
                self._alert(now, f"no stop-loss is resting for {self.by_key[k]['symbol']}; placing it again")
                self._protect(now, pid)
        elif o["status"] == "open":              # triggered, but the price fell through its limit
            p["phase"] = "closing"
            self._save()
        else:
            p["stop_id"] = o["id"]

    def reconcile(self, now, paper_options: dict, quotes, closed: list[dict], key_of) -> None:
        """paper_options: {pid: position}; closed: paper trades closed this tick; key_of(position) -> contract key."""
        self.new_day(now)
        self.quotes = quotes
        gone = {t.get("id"): t for t in closed}

        def quote(k):
            return ((quotes.prices([k]) or {}).get(k) if quotes else None) or {}

        for pid in list(self.state["pos"]):
            try:
                if self.live:
                    self._sync(now, pid, quotes)
                p = self.state["pos"].get(pid)
                if not p:
                    continue
                k, t = tuple(p["k"]), gone.get(pid)
                held = pid in paper_options and tuple(key_of(paper_options[pid])) == k
                # not on paper any more (also if an earlier exit failed or the paper record was lost): get out
                if p["phase"] == "closing" or t or not held:
                    t = t or {}
                    bid = quote(k).get("bid") or t.get("exit") or p["stop"]
                    self.close(now, pid, bid, t.get("exit"), t.get("exit_reason") or "")
                elif p["phase"] == "open":
                    self.move_stop(now, pid, paper_options[pid]["stop"])
            except Exception as e:
                self._alert(now, f"check of {pid} not finished ({type(e).__name__}: {str(e)[:60]}); it stays on record, trying again. Please check it and its stop-loss in the Angel app")
        for pid, p in paper_options.items():
            if pid in self.state["pos"] or pid in self.state["done"] or pid in gone:
                continue
            if p.get("opened", "")[:10] != now.date().isoformat():
                continue                         # never chase a position opened before this layer was on
            if self.live and (now - datetime.fromisoformat(p["opened"])).total_seconds() > LATE_MIN * 60:
                self._give_up(now, pid, f"did not buy for paper trade {pid}: it is over {LATE_MIN} minutes old")
                continue
            k = key_of(p)
            q = quote(k)
            if q.get("ask"):
                try:
                    self.open(now, pid, k, p.get("lots", 1), q["ask"], p["stop"])
                except Exception as e:
                    self._alert(now, f"buy for {pid} not finished ({type(e).__name__}: {str(e)[:60]}); looking again at the next check. Please check the Angel app")
