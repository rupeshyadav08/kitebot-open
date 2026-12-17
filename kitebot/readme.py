"""Put the latest results on the repo's front page: replaces the text between
<!-- NAME:START --> and <!-- NAME:END --> in README.md.

  python -m kitebot.readme paper README.md reports/daily_log.md
  python -m kitebot.readme backtest README.md reports/backtest_weekly.txt reports/backtest_daily.txt
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_URL = os.environ.get("KITEBOT_REPO_URL", "https://github.com/rupeshyadav08/kitebot-open")
LOG_URL = REPO_URL + "/blob/paper-state/reports/daily_log.md"
REPORTS_URL = REPO_URL + "/tree/paper-state/reports"


def replace_block(readme: str, name: str, body: str) -> str:
    start, end = f"<!-- {name}:START -->", f"<!-- {name}:END -->"
    block = f"{start}\n{body.strip()}\n{end}"
    pat = re.compile(re.escape(start) + r".*?" + re.escape(end), re.S)
    if pat.search(readme):
        return pat.sub(lambda _: block, readme)
    return readme.rstrip() + "\n\n" + block + "\n"


def sections(log_md: str) -> list[str]:
    """Run sections of daily_log.md, newest first."""
    return [m.group(0).strip() for m in re.finditer(r"^## .*?(?=^---\s*$|\Z)", log_md, re.S | re.M)]


def paper_block(log_md: str) -> str:
    secs = sections(log_md)
    if not secs:
        return "_No runs yet._"
    # newest run, plus the newest evening run with the profit table if the newest was a morning check
    show = [secs[0]]
    if "comparison" not in secs[0]:
        eve = next((x for x in secs if "comparison" in x), None)
        if eve:
            show.append(eve)
    parts = []
    for x in show:
        x = re.sub(r"^## ", "#### ", x, count=1, flags=re.M)
        parts.append(re.sub(r"^### ", "##### ", x, flags=re.M))
    return ("\n\n".join(parts) + f"\n\n[Full daily log]({LOG_URL}) · [All reports and Claude's decisions]({REPORTS_URL})\n\n"
            "_Updated automatically after every run. Paper trading only: no real money._")


def backtest_block(texts: dict[str, str]) -> str:
    out = []
    for mode, t in texts.items():
        lines = [l for l in t.splitlines() if l.strip() and not l.startswith("Monthly returns")]
        # keep the headline numbers, not the monthly table or file paths
        keep = []
        for l in lines:
            if (re.match(r"^\s*\d{4}-\d{2}", l) or l.startswith(("Trades ->", "Universe:", "date (survivorship"))
                    or "WARNING" in l):
                continue
            keep.append(l)
        out.append(f"**{mode.capitalize()} buying**\n\n```\n" + "\n".join(keep[:40]) + "\n```")
    return ("\n\n".join(out) + "\n\n_Past results on real prices; they don't guarantee future profit. Uses today's "
            "Nifty 100 members for every past date (survivorship bias), so real results would have been worse._")


def main(argv):
    kind, readme = argv[0], Path(argv[1])
    text = readme.read_text()
    if kind == "paper":
        body = paper_block(Path(argv[2]).read_text() if Path(argv[2]).exists() else "")
        text = replace_block(text, "PAPER", body)
    elif kind == "backtest":
        texts = {}
        for p in argv[2:]:
            f = Path(p)
            if f.exists():
                texts[f.stem.replace("backtest_", "")] = f.read_text()
        text = replace_block(text, "BACKTEST", backtest_block(texts))
    else:
        raise SystemExit(f"unknown kind {kind}")
    readme.write_text(text)


if __name__ == "__main__":
    main(sys.argv[1:])
