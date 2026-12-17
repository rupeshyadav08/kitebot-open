"""A pretend Angel One account for testing the real-order code. It has no network code and no keys: it
cannot touch a real account. Orders fill against the quotes it is given (live quotes in the shadow run).

Faults (each happens once): stop_no_reply (order arrives, reply lost), stop_lost (never arrives),
stop_refused_twice, partial_buy, buy_never_fills, fill_during_cancel, book_down, sell_no_reply
"""
from __future__ import annotations


class SimBroker:
    def __init__(self, quotes, by_key: dict, cash: float = 100000.0, faults=()):
        self.q, self.cash, self.faults = quotes, cash, list(faults)
        self.key_of = {str(r["token"]): k for k, r in by_key.items()}
        self.orders: list[dict] = []
        self.sent: list[dict] = []               # everything the bot tried to send
        self.min_net = 0                         # lowest position ever: below 0 means short

    def _fault(self, name: str) -> bool:
        if name in self.faults:
            self.faults.remove(name)
            return True
        return False

    def _quote(self, tok: str) -> dict:
        k = self.key_of[tok]
        return (self.q.prices([k]) or {}).get(k) or {}

    def net(self, tok: str | None = None) -> int:
        return sum(o["filled"] * (1 if o["transactiontype"] == "BUY" else -1) for o in self.orders
                   if tok is None or o["symboltoken"] == tok)

    def _fill(self, o: dict, px: float, qty: int | None = None):
        n = qty or o["qty"] - o["filled"]
        o["avg"] = (o["avg"] * o["filled"] + px * n) / (o["filled"] + n)
        o["filled"] += n
        o["status"] = "complete" if o["filled"] == o["qty"] else "open"
        self.cash += n * px * (-1 if o["transactiontype"] == "BUY" else 1)
        self.min_net = min(self.min_net, self.net(o["symboltoken"]))

    def match(self):
        for o in self.orders:
            if o["status"] not in ("open", "trigger pending") or o.get("stuck"):
                continue
            q = self._quote(o["symboltoken"])
            bid, ask, price = q.get("bid") or 0, q.get("ask") or 0, float(o["price"])
            if o["status"] == "trigger pending" and 0 < bid <= float(o["triggerprice"]):
                o["status"] = "open"
            if o["status"] != "open":
                continue
            if o["transactiontype"] == "BUY" and 0 < ask <= price:
                if self._fault("partial_buy"):
                    self._fill(o, ask, 25)
                    o["stuck"] = True
                else:
                    self._fill(o, ask)
            elif o["transactiontype"] == "SELL" and bid >= price:
                self._fill(o, bid)

    def fill_stop(self):
        """Pretend the price touched the stop and came back."""
        for o in self.orders:
            if o["status"] == "trigger pending":
                self._fill(o, float(o["triggerprice"]))

    # ---------- the SmartConnect calls the order code uses ----------
    def placeOrder(self, p: dict):
        p = dict(p)
        self.sent.append(p)
        stop = p["variety"] == "STOPLOSS"
        if stop and self._fault("stop_lost"):
            raise ConnectionError("simulated: request never arrived")
        refused = (stop and "stop_refused_twice" in self.faults) or (
            p["transactiontype"] == "BUY" and float(p["price"]) * int(p["quantity"]) > self.cash)
        if stop and refused and sum(x["variety"] == "STOPLOSS" for x in self.sent) >= 2:
            self._fault("stop_refused_twice")
        o = {**p, "orderid": str(len(self.orders) + 1), "qty": int(p["quantity"]), "filled": 0, "avg": 0.0,
             "status": "rejected" if refused else "trigger pending" if stop else "open"}
        if p["transactiontype"] == "BUY" and ("buy_never_fills" in self.faults or "fill_during_cancel" in self.faults):
            o["stuck"] = True
        self.orders.append(o)
        self.match()
        if stop and self._fault("stop_no_reply"):
            raise ConnectionError("simulated: reply lost")
        if p["transactiontype"] == "SELL" and not stop and self._fault("sell_no_reply"):
            raise ConnectionError("simulated: reply lost")
        return o["orderid"]

    def modifyOrder(self, p: dict):
        for o in self.orders:
            if o["orderid"] == str(p["orderid"]) and o["status"] == "trigger pending":
                o.update(price=p["price"], triggerprice=p["triggerprice"])
                return {"status": True}
        return {"status": False}

    def cancelOrder(self, oid, variety):
        for o in self.orders:
            if o["orderid"] == str(oid) and o["status"] in ("open", "trigger pending"):
                if o["transactiontype"] == "BUY" and self._fault("fill_during_cancel"):
                    self._fill(o, float(o["price"]))
                else:
                    o["status"] = "cancelled"
        return {"status": True}

    def orderBook(self):
        if self._fault("book_down"):
            raise ConnectionError("simulated: no answer")
        self.match()
        return {"status": True, "data": [{"orderid": o["orderid"], "status": o["status"], "ordertag": o.get("ordertag", ""),
                                          "tradingsymbol": o["tradingsymbol"], "transactiontype": o["transactiontype"],
                                          "quantity": str(o["qty"]), "filledshares": str(o["filled"]),
                                          "averageprice": o["avg"]} for o in self.orders] or None}

    def position(self):
        self.match()
        return {"status": True, "data": [{"symboltoken": t, "netqty": str(self.net(t))}
                                         for t in {o["symboltoken"] for o in self.orders}] or None}

    def rmsLimit(self):
        return {"status": True, "data": {"availablecash": f"{self.cash:.4f}"}}

    def live_stops(self) -> int:
        return sum(o["qty"] for o in self.orders if o["variety"] == "STOPLOSS" and o["status"] == "trigger pending")
