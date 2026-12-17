from datetime import datetime

import pytest

from kitebot import angel_orders as AO

NOW = datetime(2026, 12, 15, 10, 0)
K = ("NIFTY", "2026-12-22", 26000.0, "CE")
BY_KEY = {K: {"symbol": "NIFTY22DEC2626000CE", "token": 12345}}


class FakeApi:
    def __init__(self, fill=True, stop_ok=True, stop_status="trigger pending"):
        self.calls, self.fill, self.stop_ok, self.stop_status = [], fill, stop_ok, stop_status

    def placeOrder(self, p):
        self.calls.append(("place", p))
        if p["variety"] == "STOPLOSS":
            return "SL1" if self.stop_ok else None
        return "B1" if p["transactiontype"] == "BUY" else "S1"

    def orderBook(self):
        rows, gone = [], {c[1] for c in self.calls if c[0] == "cancel"}
        for c in self.calls:
            if c[0] != "place":
                continue
            p = c[1]
            oid = "SL1" if p["variety"] == "STOPLOSS" else "B1" if p["transactiontype"] == "BUY" else "S1"
            st = self.stop_status if oid == "SL1" else "complete" if self.fill or oid == "S1" else "open"
            if oid == "SL1" and not self.stop_ok:
                st = "rejected"
            if st not in ("complete", "rejected") and oid in gone:
                st = "cancelled"
            rows.append({"orderid": oid, "status": st, "quantity": p["quantity"], "ordertag": p.get("ordertag"),
                         "filledshares": p["quantity"] if st == "complete" else "0", "averageprice": p["price"],
                         "tradingsymbol": p["tradingsymbol"], "transactiontype": p["transactiontype"]})
        return {"status": True, "data": rows}

    def position(self):
        n = sum(int(r["filledshares"]) * (1 if r["transactiontype"] == "BUY" else -1) for r in self.orderBook()["data"])
        return {"status": True, "data": [{"symboltoken": "12345", "netqty": str(n)}]}

    def rmsLimit(self):
        return {"status": True, "data": {"availablecash": "100000"}}

    def modifyOrder(self, p):
        self.calls.append(("modify", p))

    def cancelOrder(self, oid, variety):
        self.calls.append(("cancel", oid, variety))


class Q:
    def __init__(self, bid=200.0, ask=201.0):
        self.bid, self.ask = bid, ask

    def prices(self, keys):
        return {k: {"bid": self.bid, "ask": self.ask} for k in keys}


@pytest.fixture(autouse=True)
def _kill(tmp_path, monkeypatch):
    monkeypatch.setenv("KITEBOT_KILL_FILE", str(tmp_path / "KILL"))
    monkeypatch.setattr(AO, "MAX_ORDER_RS", 20000.0)


def mk(tmp_path, api=None, live=False):
    o = AO.Orders(api or FakeApi(), BY_KEY, tmp_path / "live.json", tmp_path / "log", live=live)
    o.sleep = lambda s: None
    return o


def paper(stop=150.0, opened="2026-12-15T10:00"):
    return {"O1": {"stop": stop, "lots": 1, "opened": opened}}


def test_off_by_default_without_flag_and_trade_key(monkeypatch):
    monkeypatch.delenv("ANGEL_LIVE_ORDERS", raising=False)
    assert not AO.live_enabled()
    monkeypatch.setenv("ANGEL_LIVE_ORDERS", "true")
    monkeypatch.delenv("ANGEL_TRADE_API_KEY", raising=False)
    assert not AO.live_enabled()                       # flag alone is not enough


def test_dry_run_logs_but_never_calls_the_broker(tmp_path):
    api = FakeApi()
    o = mk(tmp_path, api, live=False)
    o.reconcile(NOW, paper(), Q(), [], lambda p: K)
    assert api.calls == [] and "O1" in o.state["pos"]
    log = (tmp_path / "log" / "2026-12-15.jsonl").read_text()
    assert '"what": "buy"' in log and '"what": "stop"' in log


def test_live_open_places_limit_buy_then_resting_stop_limit(tmp_path):
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(stop=150.0), Q(ask=201.0), [], lambda p: K)
    buy, sl = api.calls[0][1], api.calls[1][1]
    assert buy["ordertype"] == "LIMIT" and buy["transactiontype"] == "BUY" and float(buy["price"]) > 201.0
    assert sl["variety"] == "STOPLOSS" and sl["ordertype"] == "STOPLOSS_LIMIT" and sl["triggerprice"] == "150.00"
    assert float(sl["price"]) < 150.0 and sl["quantity"] == "65"
    assert all(c[1].get("ordertype") != "MARKET" for c in api.calls if c[0] == "place")


def test_unfilled_buy_is_cancelled_and_no_stop_is_placed(tmp_path):
    api = FakeApi(fill=False)
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(), Q(), [], lambda p: K)
    assert ("cancel", "B1", "NORMAL") in api.calls
    assert not any(c[0] == "place" and c[1]["variety"] == "STOPLOSS" for c in api.calls) and not o.state["pos"]


def test_refused_stop_order_exits_and_trips_kill_switch(tmp_path):
    api = FakeApi(stop_ok=False)
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(), Q(), [], lambda p: K)
    assert api.calls[-1][1]["transactiontype"] == "SELL" and AO.kill_file().exists() and not o.state["pos"]


def test_profit_lock_modifies_stop_only_upwards(tmp_path):
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(stop=150.0), Q(), [], lambda p: K)
    o.reconcile(NOW, paper(stop=240.0), Q(), [], lambda p: K)
    o.reconcile(NOW, paper(stop=200.0), Q(), [], lambda p: K)          # never lowered
    mods = [c[1] for c in api.calls if c[0] == "modify"]
    assert len(mods) == 1 and mods[0]["triggerprice"] == "240.00" and mods[0]["orderid"] == "SL1"


def test_target_exit_cancels_stop_and_sells_with_limit(tmp_path):
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(), Q(), [], lambda p: K)
    o.reconcile(NOW, {}, Q(bid=300.0), [{"id": "O1", "exit": 300.0, "exit_reason": "target"}], lambda p: K)
    assert ("cancel", "SL1", "STOPLOSS") in api.calls
    sell = api.calls[-1][1]
    assert sell["transactiontype"] == "SELL" and sell["ordertype"] == "LIMIT" and float(sell["price"]) < 300.0


def test_stop_exit_relies_on_exchange_stop_when_it_filled(tmp_path):
    api = FakeApi(stop_status="complete")
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(), Q(), [], lambda p: K)
    n = len(api.calls)
    o.reconcile(NOW, {}, Q(bid=140.0), [{"id": "O1", "exit": 148.0, "exit_reason": "stop"}], lambda p: K)
    assert len(api.calls) == n                          # no extra sell, no cancel


def test_daily_loss_stop_writes_kill_file_and_blocks_new_buys(tmp_path, monkeypatch):
    monkeypatch.setattr(AO, "DAILY_LOSS_RS", 3000.0)
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(), Q(ask=201.0), [], lambda p: K)
    o.reconcile(NOW, {}, Q(bid=150.0), [{"id": "O1", "exit": 150.0, "exit_reason": "failed breakout"}], lambda p: K)
    assert AO.kill_file().exists()
    n = len(api.calls)
    o.reconcile(NOW, {"O2": {"stop": 150.0, "lots": 1, "opened": "2026-12-15T11:00"}}, Q(), [], lambda p: K)
    assert len(api.calls) == n and "O2" not in o.state["pos"]


def test_size_and_instrument_caps(tmp_path, monkeypatch):
    monkeypatch.setattr(AO, "MAX_ORDER_RS", 10000.0)
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, {"O1": {"stop": 150.0, "lots": 5, "opened": "2026-12-15T10:00"}}, Q(ask=201.0), [], lambda p: K)
    assert api.calls == []                               # 65 x ~204 is over a Rs 10k cap
    assert not o.open(NOW, "O9", ("BANKNIFTY", "2026-12-22", 59000.0, "CE"), 1, 100.0, 70.0)


def test_does_not_chase_positions_opened_on_an_earlier_day(tmp_path):
    api = FakeApi()
    o = mk(tmp_path, api, live=True)
    o.reconcile(NOW, paper(opened="2026-12-14T10:00"), Q(), [], lambda p: K)
    assert api.calls == []
