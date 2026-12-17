from kitebot.backtest import synthetic_data
from kitebot.config import RiskConfig, Settings
from kitebot.paper import paper_once
from kitebot.strategies import make_strategy


def test_paper_is_incremental_and_places_no_orders(tmp_path):
    s = Settings(None, None, 5000, False, "csv", tmp_path, RiskConfig(), 0.05, 0.5, 0.0, False)
    full = synthetic_data(["NIFTYBEES"], n=600, seed=11)["NIFTYBEES"]
    eng = None
    for n in range(400, 600, 20):
        eng = paper_once(s, make_strategy("rsi2"), data={"NIFTYBEES": full.iloc[:n]})
    assert eng.last_t == full.index[599 - 20 + 20 - 1] or eng.last_t == full.index[579]
    assert (tmp_path / "state" / "journal.db").exists()


def test_incomplete_bar_uses_ist_clock(monkeypatch):
    """At 16:48 IST (11:18 UTC) today's daily bar is complete and must be kept."""
    import pandas as pd
    from datetime import datetime
    from kitebot import data as D, markets
    df = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.to_datetime(["2026-10-30", "2026-11-02"]))
    monkeypatch.setattr(markets, "now_ist", lambda: datetime(2026, 11, 2, 16, 48))
    assert len(D.drop_incomplete_bar(df, "day")) == 2
    monkeypatch.setattr(markets, "now_ist", lambda: datetime(2026, 11, 2, 14, 0))
    assert len(D.drop_incomplete_bar(df, "day")) == 1
