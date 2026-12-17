import io
import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from kitebot import options_bot as O
from kitebot.kite_quotes import Quotes, key
from kitebot.options_bot import OptPlan, State, tick
from tests.test_options_bot import WED, Client, bars, buy, daily

EXP = date(2026, 11, 9)


def instruments():
    rows, tok = [], 1
    for kind in ("CE", "PE"):
        for s in range(24000, 26001, 50):
            rows.append({"name": "NIFTY", "instrument_type": kind, "expiry": EXP, "strike": float(s), "lot_size": 65,
                         "tradingsymbol": f"NIFTY26N09{s}{kind}", "instrument_token": tok}); tok += 1
        for s in range(55000, 57001, 100):
            rows.append({"name": "BANKNIFTY", "instrument_type": kind, "expiry": date(2026, 11, 23), "strike": float(s),
                         "lot_size": 30, "tradingsymbol": f"BANKNIFTY26NOV{s}{kind}", "instrument_token": tok}); tok += 1
    return rows


class FakeKite:
    def __init__(self, price=100.0, candles=None):
        self.price, self.candles, self.quoted = price, candles or [], []

    def quote(self, syms):
        self.quoted += syms
        return {s: {"last_price": self.price, "depth": {"buy": [{"price": self.price - 0.5}],
                                                        "sell": [{"price": self.price + 0.5}]}} for s in syms}

    def historical_data(self, token, start, end, interval):
        return self.candles


def test_expiry_and_prices_from_kite():
    q = Quotes(FakeKite(), instruments())
    assert q.expiry("NIFTY", date(2026, 11, 5)) == EXP
    assert q.expiry("BANKNIFTY", date(2026, 11, 5)) == date(2026, 11, 23)
    p = q.prices([key("NIFTY", EXP, 25000, "CE"), key("NIFTY", EXP, 99999, "CE")])
    assert p == {("NIFTY", "2026-11-09", 25000, "CE"): {"bid": 99.5, "ask": 100.5, "last": 100.0}}


def test_buy_fills_at_real_ask():
    q = Quotes(FakeKite(price=80.0), instruments())
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1)])]), quotes=q)
    assert rep["prices"] == "kite"
    p = rep["opened"][0]
    assert p["entry"] == 80.5 and p["expiry"] == "2026-11-09"


def test_stop_uses_real_option_candles():
    k = FakeKite(price=80.0)
    q = Quotes(k, instruments())
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan(buys=[buy(lots=1, stop_pct=30)])]), quotes=q)
    (i, p), = st.positions.items()
    later = now + timedelta(minutes=15)
    k.candles = [{"date": now + timedelta(minutes=5), "open": 70.0, "high": 72.0, "low": 50.0, "close": 55.0}]
    k.price = 55.0
    rep = tick(st, bars(WED, later), daily(WED), 13.0, later, client=Client([]), quotes=q)
    assert rep["closed"] and rep["closed"][0]["exit_reason"] == "stop" and rep["closed"][0]["exit"] == p["stop"]


def test_no_kite_falls_back_to_estimates():
    st = State()
    now = datetime.combine(WED.date(), datetime(2026, 1, 1, 10, 0).time())
    rep = tick(st, bars(WED, now), daily(WED), 13.0, now, client=Client([OptPlan()]))
    assert rep["prices"] == "estimate"


def test_login_poll_only_trusts_own_chat(monkeypatch):
    from kitebot import kite_login as L
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t"); monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent = []
    monkeypatch.setattr(L, "send", lambda text: sent.append(text) or True)
    s = SimpleNamespace(api_key="k", api_secret="sec")
    ups = {"ok": True, "result": [
        {"update_id": 5, "message": {"chat": {"id": 99}, "text": "http://127.0.0.1:5000/?request_token=EVIL&status=success"}},
        {"update_id": 6, "message": {"chat": {"id": 42}, "text": "http://127.0.0.1:5000/?action=login&request_token=GOOD1&status=success"}}]}

    class Opener:
        def __call__(self, url, timeout=20):
            return io.BytesIO(json.dumps(ups).encode())

    class K:
        got = []
        def generate_session(self, req, api_secret):
            self.got.append(req); return {"access_token": "AT"}
    k = K()
    assert L.poll(s, opener=Opener(), kite=k) == "logged in"
    assert k.got == ["GOOD1"] and "connected" in sent[-1]
    from kitebot.auth import load_token
    assert load_token(s) == "AT"
