from kitebot.readme import backtest_block, paper_block, replace_block

LOG = """# kitebot daily log (paper trading, newest first)

## Evening run, Mon 02 Nov 2026, 16:50 IST

- **stock_momentum**: bars processed: 1

### Paper comparison, 2026-11-02

| Strategy | Equity (Rs) |
|---|---|
| claude_picks | 10000.00 |

---

## Evening run, Sun 01 Nov 2026, 15:53 IST

- old
"""


def test_paper_block_shows_only_newest_run():
    b = paper_block(LOG)
    assert "#### Evening run, Mon 02 Nov" in b and "| claude_picks | 10000.00 |" in b
    assert "Sun 01 Nov" not in b and "old" not in b


def test_replace_block_is_idempotent():
    r = "# x\n<!-- PAPER:START -->\nold\n<!-- PAPER:END -->\nrest\n"
    r2 = replace_block(r, "PAPER", "new")
    assert "old" not in r2 and "new" in r2 and r2.endswith("rest\n")
    assert replace_block(r2, "PAPER", "new") == r2


def test_backtest_block_drops_monthly_table():
    t = "Strategy stock_momentum on 100 symbols\n  total_return_pct 12.3\n\nMonthly returns %:\n 2019-01-31   0.5\n"
    b = backtest_block({"weekly": t})
    assert "total_return_pct 12.3" in b and "2019-01-31" not in b


def test_morning_check_keeps_last_profit_table():
    log = LOG.replace("## Evening run, Mon 02 Nov", "## Morning check, Tue 03 Nov 2026, 08:50 IST\n\n- **premarket**: nothing queued\n\n---\n\n## Evening run, Mon 02 Nov")
    b = paper_block(log)
    assert b.index("Morning check, Tue") < b.index("Evening run, Mon 02 Nov") and "| claude_picks |" in b
    assert "Sun 01 Nov" not in b
