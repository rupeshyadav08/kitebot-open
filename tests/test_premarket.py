import json
import pickle
from datetime import datetime, timedelta

from kitebot.claude_picks import Buy, ClaudePicks, Plan, PremarketPlan, Sell
from kitebot.config import Settings
from kitebot.paper import paper_once
from kitebot.premarket import premarket_once
from kitebot.strategies import Entry, Exit
from tests.test_claude_picks import FakeClient, pos, recent
from tests.test_stock_momentum import CFG, STOCKS, universe


def evening(tmp_path, buy=True):
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    data = recent(universe(n=400))
    plan = Plan(buys=[Buy(symbol="S3", stop_price=data["S3"]["close"].iloc[-1] * 0.95, reason="x")] if buy else [])
    eng = paper_once(s, ClaudePicks(symbols=STOCKS, client=FakeClient(plan)), data=data)
    morning = datetime.combine((eng.last_t + timedelta(days=1)).date(), datetime.min.time()).replace(hour=8, minute=45)
    return s, eng, morning


def load(s):
    with open(s.state_dir / "paper_claude_picks.pkl", "rb") as f:
        return pickle.load(f)


def test_cancel_queued_buy(tmp_path):
    s, eng, now = evening(tmp_path)
    assert [p.symbol for p in eng.pending] == ["S3"]
    fake = FakeClient(PremarketPlan(cancel_buys=[Sell(symbol="S3", reason="fraud news")]))
    out = premarket_once(s, now=now, client=fake)
    assert out["applied"]["cancelled"] == ["S3"]
    assert load(s).pending == []
    rep = json.loads((s.reports_dir / f"claude_premarket_{now:%Y-%m-%d}.json").read_text())
    assert rep["cancel_buys"][0]["symbol"] == "S3"


def test_can_only_reduce_risk(tmp_path):
    s, eng, now = evening(tmp_path)
    e = load(s)
    e.positions["S1"] = pos("S1")
    with open(s.state_dir / "paper_claude_picks.pkl", "wb") as f:
        pickle.dump(e, f)
    plan = PremarketPlan(cancel_buys=[Sell(symbol="S9", reason="not queued")],
                         exit_now=[Sell(symbol="S1", reason="results shock"), Sell(symbol="S7", reason="not held")])
    out = premarket_once(s, now=now, client=FakeClient(plan))
    assert out["applied"] == {"cancelled": [], "exit_at_open": ["S1"]}
    pend = load(s).pending
    assert any(isinstance(p, Entry) and p.symbol == "S3" for p in pend)      # evening buy kept
    assert any(isinstance(p, Exit) and p.symbol == "S1" for p in pend)
    assert not any(p.symbol in ("S7", "S9") for p in pend)


def test_nothing_to_review_means_no_call(tmp_path):
    s, eng, now = evening(tmp_path, buy=False)
    fake = FakeClient(PremarketPlan())
    assert premarket_once(s, now=now, client=fake) is None
    assert fake.messages.calls == []


def test_failure_keeps_evening_plan(tmp_path):
    s, eng, now = evening(tmp_path)
    assert premarket_once(s, now=now, client=FakeClient(PremarketPlan(), fail=True)) is None
    assert [p.symbol for p in load(s).pending] == ["S3"]


def test_stale_state_skipped(tmp_path):
    s, eng, now = evening(tmp_path)
    fake = FakeClient(PremarketPlan())
    assert premarket_once(s, now=now + timedelta(days=10), client=fake) is None
    assert fake.messages.calls == []


def test_too_late_after_open(tmp_path):
    s, eng, now = evening(tmp_path)
    fake = FakeClient(PremarketPlan(cancel_buys=[Sell(symbol="S3", reason="late news")]))
    late = now.replace(hour=11, minute=0)
    if late.weekday() >= 5:                       # make sure it's a weekday
        late += timedelta(days=7 - late.weekday())
    assert premarket_once(s, now=late, client=fake) is None
    assert fake.messages.calls == [] and [p.symbol for p in load(s).pending] == ["S3"]


def test_second_morning_run_is_skipped(tmp_path):
    s, eng, now = evening(tmp_path)
    fake = FakeClient(PremarketPlan())
    assert premarket_once(s, now=now, client=fake) is not None
    n = len(fake.messages.calls)
    assert premarket_once(s, now=now.replace(minute=52), client=fake) is None
    assert len(fake.messages.calls) == n
