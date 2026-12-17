"""Mask login tokens and API keys in text files before they are uploaded: python -m kitebot.redact DIR...

Broker libraries can print a whole request, login token included, when it fails. Those lines end up in
our logs, so every log is cleaned before it leaves the machine. Files are changed in place."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

PATTERNS = [re.compile(p) for p in (
    r"eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*){0,2}",                     # JWT login tokens
    r"sk-ant-[A-Za-z0-9_-]{8,}", r"github_pat_[A-Za-z0-9_]{10,}", r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"\b[0-9]{8,10}:[A-Za-z0-9_-]{30,}",                                  # Telegram bot token
    r"(?<=X-PrivateKey': ')[^']+", r"(?<=x-access-token:)[^@\s]+")]
SECRET_VARS = re.compile(r"(API_KEY|SECRET|TOKEN|MPIN|CLIENT_CODE|CHAT_ID)$")
TEXT = {".md", ".txt", ".log", ".json", ".jsonl", ".csv"}


def redact(text: str, env=None) -> str:
    for p in PATTERNS:
        text = p.sub("[hidden]", text)
    for k, v in (os.environ if env is None else env).items():
        if SECRET_VARS.search(k) and len(v) >= 6:
            text = text.replace(v, "[hidden]")
    return text


def main(dirs: list[str]) -> int:
    n = 0
    for d in dirs:
        for f in Path(d).rglob("*"):
            if f.is_file() and (f.suffix in TEXT or ".log" in f.name):
                old = f.read_text(errors="replace")
                new = redact(old)
                if new != old:
                    f.write_text(new)
                    n += 1
    print(f"[redact] masked secrets in {n} file(s)") if n else None
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
