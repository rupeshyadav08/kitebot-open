from datetime import date, datetime

from kitebot.angel_quotes import Quotes, _instruments
from kitebot.kite_quotes import key


def master():
    rows = []
    for i, (exp, s, k) in enumerate([("09NOV2026", 24400, "CE"), ("09NOV2026", 24400, "PE"), ("17NOV2026", 24400, "CE"),
                                     ("23NOV2026", 57000, "CE")]):
        name = "NIFTY" if s < 30000 else "BANKNIFTY"
        rows.append({"token": str(1000 + i), "symbol": f"{name}{exp}{s}{k}", "name": name, "expiry": exp,
                     "strike": f"{s * 100}.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO"})
    rows.append({"token": "1", "symbol": "NIFTY", "name": "NIFTY", "expiry": "", "strike": "-1", "instrumenttype": "AMXIDX",
                 "exch_seg": "NSE"})
    return rows


class FakeApi:
    def __init__(self):
        self.calls = []

    def getMarketData(self, mode, tokens):
        self.calls.append((mode, tokens))
        return {"status": True, "data": {"fetched": [
            {"symbolToken": t, "ltp": 214.0, "depth": {"buy": [{"price": 213.5}], "sell": [{"price": 214.5}]}}
            for t in tokens["NFO"]], "unfetched": []}}

    def getCandleData(self, p):
        assert p["interval"] == "FIVE_MINUTE" and p["exchange"] == "NFO"
        return {"status": True, "data": [["2026-11-05T09:45:00+05:30", 166.0, 175.0, 150.0, 170.0, 1000]]}

    def placeOrder(self, *a, **k):          # must never be called
        raise AssertionError("no orders, ever")


def test_angel_contracts_prices_and_candles(tmp_path):
    rows = _instruments(tmp_path, date(2026, 11, 5), fetch=master)
    q = Quotes(FakeApi(), rows)
    assert q.expiry("NIFTY", date(2026, 11, 5)) == date(2026, 11, 9)
    assert q.expiry("NIFTY", date(2026, 11, 9), datetime(2026, 1, 1, 15, 20).time()) == date(2026, 11, 17)
    k = key("NIFTY", date(2026, 11, 9), 24400, "CE")
    assert q.prices([k, key("NIFTY", date(2026, 11, 9), 99999, "CE")]) == {k: {"bid": 213.5, "ask": 214.5, "last": 214.0}}
    bars = q.option_bars(k, datetime(2026, 11, 5, 9, 45), datetime(2026, 11, 5, 10, 0))
    assert list(bars.index) == [datetime(2026, 11, 5, 9, 45)] and bars["low"].iloc[0] == 150.0
    assert (tmp_path / "angel_nfo_2026-11-05.json").exists()


def test_no_order_code_in_angel_module():
    import inspect
    from kitebot import angel_quotes
    src = inspect.getsource(angel_quotes)
    assert "placeOrder" not in src and "modifyOrder" not in src
