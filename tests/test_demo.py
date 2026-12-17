import pytest

from kitebot.config import Settings
from kitebot.demo import buy, sell
from tests.test_stock_momentum import CFG


def test_demo_round_trip(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    t = buy(s, "ZYDUSLIFE", price_fn=lambda sym: 1000.0)
    assert t["qty"] == 5 and t["buy_charges"] > 0
    with pytest.raises(SystemExit):
        buy(s, "TCS", price_fn=lambda sym: 1000.0)              # one demo at a time
    r = sell(s, price_fn=lambda sym: 1010.0)
    assert r["gross"] == pytest.approx(50.0)
    assert r["net"] == pytest.approx(50.0 - r["buy_charges"] - r["sell_charges"])
    with pytest.raises(SystemExit):
        sell(s, price_fn=lambda sym: 1010.0)
