"""A full week of paper trading, day by day, the way GitHub runs it: Claude buys, the order
fills at the next open, a stop is hit, Claude buys again and later sells. Checks prices,
charges, cash, the journal, the comparison table, the README block and the Telegram text."""
import json
from datetime import datetime

import pandas as pd
import pytest

from kitebot.claude_picks import Buy, ClaudePicks, Plan, Sell
from kitebot.config import Settings
from kitebot.journal import compare
from kitebot.mdlog import to_markdown
from kitebot.notify import build_message, send
from kitebot.paper import paper_once
from kitebot.readme import paper_block
from tests.test_claude_picks import Resp, recent
from tests.test_stock_momentum import CFG, STOCKS, universe

SLIP = 0.05 / 100


class ScriptedClient:
    """Returns a different plan each evening."""
    def __init__(self, plans):
        outer = self

        class M:
            def create(self, **kw):
                return Resp()

            def parse(self, **kw):
                return Resp(parsed=outer.plans.pop(0) if outer.plans else Plan())
        self.plans, self.messages = list(plans), M()


def set_bar(df, t, o, h, l, c):
    df.loc[t, ["open", "high", "low", "close"]] = [o, h, l, c]


@pytest.fixture
def week(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    data = recent(universe(n=400))
    idx = data["NIFTYBEES"].index
    b = list(idx[-6:])
    c0 = float(data["S3"].loc[b[0], "close"])
    s3 = data["S3"]
    set_bar(s3, b[1], c0, c0 * 1.01, c0 * 0.99, c0 * 1.005)       # buy fills at this open
    set_bar(s3, b[2], c0 * 1.0, c0 * 1.0, c0 * 0.90, c0 * 0.91)    # falls through the 5% stop
    for t in b[3:]:
        set_bar(s3, t, c0 * 0.91, c0 * 0.92, c0 * 0.90, c0 * 0.91)
    s5 = data["S5"]
    c2 = float(s5.loc[b[2], "close"])
    set_bar(s5, b[3], c2, c2 * 1.02, c2 * 0.99, c2 * 1.02)         # buy fills here
    set_bar(s5, b[4], c2 * 1.03, c2 * 1.04, c2 * 1.0, c2 * 1.03)   # Claude's sell fills at this open
    set_bar(s5, b[5], c2 * 1.03, c2 * 1.04, c2 * 1.0, c2 * 1.03)
    plans = [Plan(buys=[Buy(symbol="S3", stop_price=c0 * 0.95, reason="breakout")], market_view="day0"),
             Plan(market_view="day1"),
             Plan(buys=[Buy(symbol="S5", stop_price=c2 * 0.95, reason="strong trend")], market_view="day2"),
             Plan(sells=[Sell(symbol="S5", reason="weak results")], market_view="day3")]
    client = ScriptedClient(plans)
    engs = []
    for k, t in enumerate(b[:5]):
        sl = {sym: df.loc[:t] for sym, df in data.items()}
        st = ClaudePicks(symbols=STOCKS, client=client, recent_days=100000)
        e = paper_once(s, st, data=sl, now=datetime.combine(t.date(), datetime.min.time()).replace(hour=18))
        engs.append(e)
    return s, data, b, c0, c2, engs


def test_full_week(week, capsys):
    s, data, b, c0, c2, engs = week
    e0, e1, e2, e3, e4 = engs
    # day 0: buy queued, nothing filled
    assert [p.symbol for p in e0.pending] == ["S3"] and not e0.positions
    # day 1: filled at day-1 open plus slippage, charges taken from cash
    p = e1.positions["S3"]
    assert p.entry_price == pytest.approx(c0 * (1 + SLIP))
    assert 0 < p.qty * (p.entry_price - c0 * 0.95) <= 10000 * 0.02 + 1     # risk ~2% of the account
    assert p.qty * p.entry_price <= 5000 + 1                                 # max 50% of equity
    assert e1.cash == pytest.approx(10000 - p.qty * p.entry_price - p.entry_charges)
    assert p.entry_charges > 0
    # day 2: stop hit inside the bar, sold at the stop minus slippage, loss after charges
    t1 = e2.trades[0]
    assert t1.symbol == "S3" and t1.reason == "stop"
    assert t1.exit_price == pytest.approx(c0 * 0.95 * (1 - SLIP))
    assert t1.net == pytest.approx(t1.gross - t1.charges) and t1.net < 0
    assert t1.charges > 15.34                                                # includes the DP charge on the sell
    # day 3: second buy filled; day 4: Claude's sell filled at the open
    assert "S5" in e3.positions
    t2 = e4.trades[1]
    assert t2.symbol == "S5" and t2.reason.startswith("claude: weak results")
    assert t2.exit_price == pytest.approx(c2 * 1.03 * (1 - SLIP))
    assert t2.net > 0
    # money adds up: no positions left, equity = start + sum of net P&L
    assert not e4.positions
    assert e4.equity() == pytest.approx(10000 + t1.net + t2.net)
    # the comparison table agrees
    table = compare(s.state_dir / "journal.db", "paper", s.reports_dir)
    row = next(l for l in table.splitlines() if l.startswith("| claude_picks"))
    assert f"{e4.equity():.2f}" in row and "| 2 |" in row and f"{t1.net + t2.net:.2f}" in row
    # Claude's plans are saved each day
    assert json.loads((s.reports_dir / f"claude_plan_{b[3].date()}.json").read_text())["sells"][0]["symbol"] == "S5"


def test_messages_and_readme(week, capsys):
    s, data, b, c0, c2, engs = week
    msg1 = build_message("Evening", {"claude_picks": engs[1]}, 10000, "day1")
    assert "Holding" in msg1 and "S3" in msg1 and "Bought" in msg1
    msg2 = build_message("Evening", {"claude_picks": engs[2]}, 10000, "day2")
    assert "🔴 Sold S3" in msg2 and "Will buy S5 at the next open" in msg2
    msg4 = build_message("Evening", {"claude_picks": engs[4]}, 10000, None)
    assert "✅ Sold S5" in msg4 and "Closed trades so far: 2, 1 winners" in msg4
    assert len(msg4) < 4096
    # the daily log and README block render the same run
    out = "\n".join(["[paper:claude_picks] bars processed: 1", "",
                     compare(s.state_dir / "journal.db", "paper")])
    block = paper_block("# t\n\n" + to_markdown("Evening run", out))
    assert "| claude_picks |" in block


def test_telegram_send_and_failure(capsys):
    sent = {}

    class R:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return self.body

    def ok(req, timeout):
        sent["url"], sent["data"] = req.full_url, req.data.decode()
        return R(b'{"ok": true}')
    assert send("hello <b>x</b>", token="TOKEN123", chat_id="42", opener=ok)
    assert "botTOKEN123/sendMessage" in sent["url"] and "chat_id=42" in sent["data"]

    def boom(req, timeout):
        raise OSError("https://api.telegram.org/botTOKEN123 unreachable")
    assert not send("x", token="TOKEN123", chat_id="42", opener=boom)
    assert "TOKEN123" not in capsys.readouterr().out                        # never print the token
    assert not send("x", token=None, chat_id=None)                          # not set up: skip quietly


def test_rules_bot_three_months_day_by_day(tmp_path, monkeypatch):
    """Run the rules bot once per day for ~3 months, as the schedule does, and check the books
    balance every day: cash + holdings = equity, and realised + unrealised P&L = equity - start."""
    from kitebot.strategies import StockMomentum
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    s = Settings(None, None, 5000, False, "csv", tmp_path, CFG, 0.05, 0.5, 0.0, False)
    data = universe(n=700, seed=0)          # a seed where the market is above its 200-day average
    days = data["NIFTYBEES"].index[-65:]
    for t in days:
        sl = {sym: df.loc[:t] for sym, df in data.items()}
        e = paper_once(s, StockMomentum(symbols=STOCKS, min_adv_cr=0, max_price=1e9), data=sl,
                       now=datetime.combine(t.date(), datetime.min.time()).replace(hour=18))
        held = sum(p.qty * e.last_close[sym] for sym, p in e.positions.items())
        assert e.equity() == pytest.approx(e.cash + held)
        unreal = sum(p.qty * (e.last_close[sym] - p.entry_price) - p.entry_charges for sym, p in e.positions.items())
        assert e.equity() - 10000 == pytest.approx(sum(tr.net for tr in e.trades) + unreal, abs=0.01)
        assert len(e.positions) <= 2 and e.cash >= -0.01
    assert e.trades or e.positions, "expected the rules bot to trade at least once in 3 months"
    # a repeat run on the same day changes nothing (the back-up schedule slot)
    before = (e.cash, len(e.trades), dict(e.positions))
    e2 = paper_once(s, StockMomentum(symbols=STOCKS, min_adv_cr=0, max_price=1e9), data=sl,
                    now=datetime.combine(t.date(), datetime.min.time()).replace(hour=19))
    assert (e2.cash, len(e2.trades)) == before[:2] and e2.run_bars == 0
