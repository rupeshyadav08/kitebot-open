import pandas as pd
import pytest

from kitebot.claude_picks import Buy, ClaudePicks, Plan, RaiseStop, Sell
from kitebot.config import RiskConfig, Settings
from kitebot.paper import paper_once
from kitebot.strategies import Entry, Exit, MoveStop, Position
from tests.test_stock_momentum import CFG, STOCKS, universe


class Block:
    def __init__(self, text):
        self.type, self.text = "text", text


class Resp:
    def __init__(self, stop_reason="end_turn", content=None, parsed=None):
        self.stop_reason, self.content, self.parsed_output = stop_reason, content or [Block("notes")], parsed


class FakeMessages:
    def __init__(self, plan, fail=False):
        self.plan, self.fail, self.calls = plan, fail, []

    def create(self, **kw):
        self.calls.append(("create", kw))
        if self.fail:
            raise RuntimeError("network down")
        return Resp()

    def parse(self, **kw):
        self.calls.append(("parse", kw))
        return Resp(parsed=self.plan)


class FakeClient:
    def __init__(self, plan, fail=False):
        self.messages = FakeMessages(plan, fail)


def recent(data):
    """Shift synthetic data so its last bar is yesterday (Claude is only asked about recent bars)."""
    end = pd.Timestamp.now().normalize() - pd.Timedelta(days=1)
    out = {}
    for s, df in data.items():
        df = df.copy()
        df.index = pd.bdate_range(end=end, periods=len(df))
        out[s] = df
    return out


def pos(sym, price=100.0):
    return Position(sym, 1, 10, price, pd.Timestamp("2026-10-01"), stop=price * 0.9)


def test_enforce_drops_anything_outside_the_rules():
    st = ClaudePicks(symbols=STOCKS, client=FakeClient(Plan()))
    prices = {"S1": 100.0, "S2": 200.0, "S3": 50.0, "S4": 3000.0}
    plan = Plan(sells=[Sell(symbol="S9", reason="not held"), Sell(symbol="S1", reason="news")],
                buys=[Buy(symbol="S2", stop_price=210, reason="stop above price"),
                      Buy(symbol="S3", stop_price=30, reason="stop too far"),
                      Buy(symbol="S4", stop_price=2900, reason="too expensive"),
                      Buy(symbol="ZZZ", stop_price=1, reason="not in universe"),
                      Buy(symbol="S2", stop_price=190, reason="ok"),
                      Buy(symbol="S3", stop_price=47, reason="ok"),
                      Buy(symbol="S5", stop_price=1, reason="no slot left")],
                raise_stops=[RaiseStop(symbol="S6", new_stop=95)])
    sigs = st.enforce(plan, {"S1": pos("S1"), "S6": pos("S6")}, {**prices, "S6": 100.0, "S5": 10.0})
    exits = [s.symbol for s in sigs if isinstance(s, Exit)]
    entries = [s.symbol for s in sigs if isinstance(s, Entry)]
    moves = [s.symbol for s in sigs if isinstance(s, MoveStop)]
    assert exits == ["S1"]
    assert entries == ["S2"]          # S1 sold -> only 1 free slot (S6 still held)
    assert moves == ["S6"]


def test_paper_with_claude_places_no_orders_and_logs_plan(tmp_path):
    class NoOrders:
        def __getattr__(self, name):
            raise AssertionError("touched the broker")
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    plan = Plan(buys=[Buy(symbol="S3", stop_price=0.0, reason="placeholder")])
    data = recent(universe(n=400))
    close = data["S3"]["close"].iloc[-1]
    plan.buys[0].stop_price = close * 0.95
    fake = FakeClient(plan)
    eng = paper_once(s, ClaudePicks(symbols=STOCKS, client=fake), kite=NoOrders(), data=data)
    assert [c[0] for c in fake.messages.calls] == ["create", "parse"]
    assert [p.symbol for p in eng.pending] == ["S3"]
    assert eng.strategy.last_plan["buys"][0]["symbol"] == "S3"


def test_api_failure_means_do_nothing():
    data = recent(universe(n=400))
    st = ClaudePicks(symbols=STOCKS, client=FakeClient(Plan(), fail=True))
    prepared = st.prepare(data)
    t = data["NIFTYBEES"].index[-1]
    assert st.on_bar(t, prepared, {}) == []
    assert "error" in st.last_plan


def test_old_bars_never_sent_to_claude():
    data = universe(n=400)              # synthetic dates in 2020-21
    fake = FakeClient(Plan())
    st = ClaudePicks(symbols=STOCKS, client=fake)
    prepared = st.prepare(data)
    assert st.on_bar(data["NIFTYBEES"].index[-1], prepared, {}) == []
    assert fake.messages.calls == []


def test_backtest_and_live_refuse(tmp_path, monkeypatch):
    from kitebot import __main__ as m
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="can't be backtested"):
        m.main(["backtest", "--strategy", "claude_picks", "--source", "synthetic"])
    with pytest.raises(SystemExit, match="paper/backtest only"):
        m.main(["live", "--strategy", "claude_picks", "--confirm-live"])


def test_pause_turn_keeps_earlier_research(capsys):
    class SearchBlock:
        def __init__(self, content):
            self.type, self.content = "web_search_tool_result", content

    class Err:
        error_code = "max_uses_exceeded"

    class Paused(FakeMessages):
        def create(self, **kw):
            self.calls.append(("create", kw))
            n = len([c for c in self.calls if c[0] == "create"])
            if n <= 2:
                return Resp("pause_turn", [SearchBlock([object(), object()]), Block(f"part {n}")])
            return Resp("end_turn", [SearchBlock(Err()), Block("part 2")])

    fc = FakeClient(Plan(market_view="x", sells=[], buys=[], raise_stops=[]))
    fc.messages = Paused(fc.messages.plan)
    cp = ClaudePicks(client=fc)
    cp._ask("prompt")
    third = [c for c in fc.messages.calls if c[0] == "create"][2][1]["messages"]
    assert [m["role"] for m in third] == ["user", "assistant", "assistant"]
    out = capsys.readouterr().out
    assert "web search ok: 2 results" in out and "web search failed: max_uses_exceeded" in out
