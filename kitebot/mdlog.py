"""Turn one run's console output into a Markdown section and put it at the top of
reports/daily_log.md (newest run first), so the log reads well on GitHub.

Usage: python -m kitebot daily | python -m kitebot.mdlog "Evening run 2026-11-02 16:15 IST" reports/daily_log.md
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

TITLE = "# kitebot daily log (paper trading, newest first)\n"


def to_markdown(title: str, text: str) -> str:
    out = [f"## {title}", ""]
    in_table = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("|"):
            if not in_table:
                out.append("")
            out.append(line)
            in_table = True
            continue
        if in_table:
            out.append("")
            in_table = False
        s = re.sub(r"\S*/(reports|state)/", r"\1/", line.strip())     # drop runner paths
        if s.startswith("#"):
            out += ["", "### " + s.lstrip("# "), ""]
        elif s.startswith("view:"):
            out += ["", "> **Claude's view:** " + s[5:].strip(), ""]
        elif m := re.match(r"\[(paper:)?([\w ]+)\]\s*(.*)", s):
            out.append(f"- **{m.group(2)}**: {m.group(3)}")
        elif raw.startswith("  "):
            out.append("  - " + s)
        else:
            out.append("- " + s)
    return "\n".join(out).rstrip() + "\n"


def prepend(path: Path, section: str) -> None:
    old = path.read_text() if path.exists() else ""
    body = old[len(TITLE):].lstrip("\n") if old.startswith(TITLE) else old
    path.write_text(TITLE + "\n" + section + ("\n---\n\n" + body if body.strip() else ""))


if __name__ == "__main__":
    text = sys.stdin.read()
    sys.stdout.write(text)            # still show everything in the Actions log
    prepend(Path(sys.argv[2]), to_markdown(sys.argv[1], text))
