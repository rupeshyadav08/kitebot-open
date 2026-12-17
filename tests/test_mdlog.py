from kitebot.mdlog import TITLE, prepend, to_markdown

OUT = """[paper:stock_momentum] bars processed: 1  equity Rs 10000.00
[paper:claude_picks] Claude's decisions -> /home/runner/work/kitebot/kitebot/reports/claude_plan_2026-10-30.json
  BUY TCS (stop 3800): strong results
  view: Downtrend.

# Paper comparison, 2026-11-01

| Strategy | Equity |
|---|---|
| claude_picks | 10000 |
"""


def test_markdown_and_newest_first(tmp_path):
    md = to_markdown("Evening run", OUT)
    assert "- **stock_momentum**: bars processed" in md
    assert "reports/claude_plan_2026-10-30.json" in md and "/home/runner" not in md
    assert "  - BUY TCS (stop 3800): strong results" in md
    assert "> **Claude's view:** Downtrend." in md
    assert "\n\n| Strategy | Equity |\n|---|---|\n| claude_picks | 10000 |" in md
    f = tmp_path / "log.md"
    prepend(f, to_markdown("first", OUT))
    prepend(f, to_markdown("second", OUT))
    text = f.read_text()
    assert text.startswith(TITLE) and text.count(TITLE) == 1
    assert text.index("## second") < text.index("## first")
