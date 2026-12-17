"""Live order flow against a fake Kite client. No network, no real orders."""
import pandas as pd
import pytest

from kitebot import live as L
from kitebot.config import RiskConfig, Settings
from kitebot.strategies import Entry, Exit, Strategy


class FakeKite:
    EXCHANGE_NSE = "NSE"; VARIETY_REGULAR = "regular"; VARIETY_AMO = "amo"
    ORDER_TYPE_LIMIT = "LIMIT"; ORDER_TYPE_MARKET = "MARKET"; ORDER_TYPE_SL = "SL"
    GTT_TYPE_SINGLE = "single"; GTT_TYPE_OCO = "two-leg"; MARKET_PROTECTION_AUTO = -1

    def __init__(self):
        self.orders, self.gtts, self.status, self.n = [], {}, {}, 0

    def place_order(self, **kw):
        self.n += 1
        oid = f"O{self.n}"
        self.orders.append((oid, kw))
        self.status[oid] = {"status": "OPEN"}
        return oid

    def order_history(self, oid): return [self.status[oid]]
    def cancel_order(self, variety, oid): self.status[oid] = {"status": "CANCELLED"}
    def margins(self, seg): return {"available": {"live_balance": 100000.0}}
    def ltp(self, k): raise RuntimeError("no data on Personal")

    def place_gtt(self, ttype, sym, exch, triggers, last, legs):
        gid = len(self.gtts) + 1
        self.gtts[gid] = {"type": ttype, "triggers": triggers, "legs": legs, "status": "active"}
        return {"trigger_id": gid}

    def get_gtt(self, gid): return self.gtts[gid]
    def delete_gtt(self, gid): self.gtts[gid]["status"] = "deleted"


class Scripted(Strategy):
    name, symbols, product = "scripted", ["NIFTYBEES"], "CNC"
    def __init__(self): self.queue = []
    def on_bar(self, t, hist, positions): return self.queue.pop(0) if self.queue else []


def settings(tmp_path, live=True, **risk):
    return Settings(None, None, 5000, live, "csv", tmp_path, RiskConfig(**risk), 0.05, 0.5, 0.0, False)


def hist(n, price=100.0):
    idx = pd.bdate_range("2025-01-01", periods=n)
    return {"NIFTYBEES": pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "volume": 0},
                                      index=idx)}


@pytest.fixture(autouse=True)
def closed_market(monkeypatch):
    monkeypatch.setattr(L, "is_market_open", lambda now=None: False)


def test_refuses_without_live_flag(tmp_path):
    with pytest.raises(SystemExit):
        L.LiveTrader(settings(tmp_path, live=False), Scripted(), FakeKite())


def test_entry_is_limit_amo_sized_and_then_protected(tmp_path):
    k, st = FakeKite(), Scripted()
    tr = L.LiveTrader(settings(tmp_path), st, k)
    st.queue = [[Entry("NIFTYBEES", "BUY", stop=97, ref_price=100)]]
    tr.run_once(hist(5))
    oid, kw = k.orders[0]
    assert kw["order_type"] == "LIMIT" and kw["variety"] == "amo" and kw["tag"] == "kitebot"
    assert kw["price"] == 100.5                     # 0.5% buffer
    assert kw["quantity"] * 3 <= 60                 # 2% of Rs 3000 virtual capital
    # broker fills it overnight; next run must place a GTT stop
    k.status[oid] = {"status": "COMPLETE", "filled_quantity": kw["quantity"], "average_price": 100.2}
    tr.run_once(hist(6))
    assert "NIFTYBEES" in tr.st["positions"]
    g = k.gtts[tr.st["positions"]["NIFTYBEES"]["gtt_id"]]
    assert g["type"] == "single" and g["triggers"] == [97.0] and g["legs"][0]["transaction_type"] == "SELL"


def test_symbol_allowlist_and_kill_switch(tmp_path):
    k, st = FakeKite(), Scripted()
    s = settings(tmp_path)
    tr = L.LiveTrader(s, st, k)
    st.queue = [[Entry("RELIANCE", "BUY", stop=97, ref_price=100)]]
    tr.run_once(hist(5))
    assert k.orders == []
    s.kill_file.write_text("on")
    st.queue = [[Entry("NIFTYBEES", "BUY", stop=97, ref_price=100)]]
    tr.run_once(hist(6))
    assert k.orders == []


def test_exit_removes_gtt_then_sells(tmp_path):
    k, st = FakeKite(), Scripted()
    tr = L.LiveTrader(settings(tmp_path), st, k)
    st.queue = [[Entry("NIFTYBEES", "BUY", stop=97, ref_price=100)], [], [Exit("NIFTYBEES", "rule")]]
    tr.run_once(hist(5))
    oid, kw = k.orders[0]
    k.status[oid] = {"status": "COMPLETE", "filled_quantity": kw["quantity"], "average_price": 100.0}
    tr.run_once(hist(6))
    gid = tr.st["positions"]["NIFTYBEES"]["gtt_id"]
    tr.run_once(hist(7, 103.0))
    assert k.gtts[gid]["status"] == "deleted"
    xid, xkw = k.orders[-1]
    assert xkw["transaction_type"] == "SELL" and xkw["order_type"] == "LIMIT"
    k.status[xid] = {"status": "COMPLETE", "average_price": 102.5}
    tr.run_once(hist(8, 103.0))
    assert tr.st["positions"] == {} and tr.st["realized"] != 0


def test_daily_loss_flattens(tmp_path):
    k, st = FakeKite(), Scripted()
    tr = L.LiveTrader(settings(tmp_path, max_loss_per_trade_pct=10, max_position_value_pct=100), st, k)
    st.queue = [[Entry("NIFTYBEES", "BUY", stop=80, ref_price=100)]]
    tr.run_once(hist(5))
    oid, kw = k.orders[0]
    k.status[oid] = {"status": "COMPLETE", "filled_quantity": kw["quantity"], "average_price": 100.0}
    tr.run_once(hist(6))
    tr.risk.state.day_start_equity = 3000
    tr.run_once(hist(7, 75.0))                       # gap far below the stop: loss > 5% of capital
    assert any(o[1]["transaction_type"] == "SELL" for o in k.orders)
    assert tr.risk.blocked_reason()
