"""Telegram summary after each paper run: what each bot bought and sold, what it holds,
and its profit so far. Sends only if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set
(GitHub Actions secrets). A failed send never fails the run.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)
LIMIT = 3900                      # Telegram's limit is 4096 characters
README_URL = os.environ.get("KITEBOT_REPO_URL", "https://github.com/rupeshyadav08/kitebot-open")


def rs(x: float, sign: bool = False) -> str:
    s = f"{abs(x):,.2f}".rstrip("0").rstrip(".")
    if sign:
        return ("+" if x >= 0 else "-") + "₹" + s
    return ("-" if x < 0 else "") + "₹" + s


def bot_lines(name: str, eng, start_capital: float) -> list[str]:
    eq = eng.equity()
    total = eq - start_capital
    today = eq - getattr(eng, "run_start_equity", eq)
    out = [f"<b>{name}</b>: equity {rs(eq)} ({rs(total, True)}, {total / start_capital * 100:+.2f}% since start)"]
    if getattr(eng, "run_bars", 0):
        out.append(f"  Change this run: {rs(today, True)}")
    for _, kind, text in getattr(eng, "run_events", []):
        if kind == "ENTRY":
            m = re.match(r"(BUY|SELL) (\d+) (\S+) @ ([\d.]+) stop ([\d.]+)", text)
            if m:
                out.append(f"  🟢 Bought {m.group(2)} {m.group(3)} @ ₹{float(m.group(4)):,.2f} (stop ₹{float(m.group(5)):,.2f})")
                continue
        if kind == "EXIT":
            m = re.match(r"(\S+) @ ([\d.]+) net Rs (-?[\d.]+) \((.*)\)", text)
            if m:
                net = float(m.group(3))
                out.append(f"  {'✅' if net > 0 else '🔴'} Sold {m.group(1)} @ ₹{float(m.group(2)):,.2f}, "
                           f"profit {rs(net, True)} after charges ({m.group(4)[:80]})")
                continue
        out.append(f"  {kind}: {text[:120]}")
    for sym, p in eng.positions.items():
        px = eng.last_close.get(sym, p.entry_price)
        upl = p.side * p.qty * (px - p.entry_price)
        out.append(f"  Holding {p.qty} {sym}: bought ₹{p.entry_price:,.2f}, now ₹{px:,.2f} ({rs(upl, True)}), "
                   f"stop ₹{p.stop:,.2f}")
    for sig in eng.pending:
        kind = "buy" if type(sig).__name__ == "Entry" else "sell"
        out.append(f"  ⏳ Will {kind} {sig.symbol} at the next open")
    if len(out) == 1 or (len(out) == 2 and out[1].startswith("  Change")):
        out.append("  No trades, holding cash" if not eng.positions else "  No changes")
    closed = getattr(eng, "trades", [])
    if closed:
        wins = sum(1 for t in closed if t.net > 0)
        out.append(f"  Closed trades so far: {len(closed)}, {wins} winners, net {rs(sum(t.net for t in closed), True)}")
    return out


def build_message(title: str, engines: dict, start_capital: float, view: str | None = None) -> str:
    parts = [f"📊 <b>kitebot paper trading</b> · {esc(title)}", "<i>Virtual money only, no real orders.</i>", ""]
    for name, eng in engines.items():
        if eng is not None:
            parts += [esc_keep_b(x) for x in bot_lines(name, eng, start_capital)] + [""]
    if view:
        parts += [f"🤖 <b>Claude's view:</b> {esc(view[:700])}", ""]
    parts.append(f'<a href="{README_URL}">Full results</a>')
    text = "\n".join(parts)
    return text if len(text) <= LIMIT else text[:LIMIT - 1] + "…"


def esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def esc_keep_b(s: str) -> str:
    return esc(s).replace("&lt;b&gt;", "<b>").replace("&lt;/b&gt;", "</b>")


def split_message(text: str, limit: int = LIMIT) -> list[str]:
    """Cut a long message into parts Telegram accepts, between lines so HTML tags stay whole
    (our tags open and close on one line). A single over-long line is cut at a space."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            cut = line.rfind(" ", 1, limit + 1)
            cut = cut if cut > 0 else limit
            parts.append(line[:cut])
            line = line[cut:].lstrip(" ")
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return [p for p in parts if p.strip()]


def send(text: str, token: str | None = None, chat_id: str | None = None, opener=None) -> bool:
    """Send text, in several messages if it is over Telegram's limit. True only if every part was sent."""
    token = token or os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("[telegram] not set up (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID); skipping")
        return False
    return all([_send_one(part, token, chat_id, opener) for part in split_message(text)])


def _send_one(text: str, token: str, chat_id: str, opener=None) -> bool:
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        with (opener or urllib.request.urlopen)(req, timeout=20) as r:
            ok = json.loads(r.read().decode()).get("ok", False)
        print("[telegram] sent" if ok else "[telegram] Telegram refused the message")
        return bool(ok)
    except Exception as e:                       # never let a notification break trading
        print(f"[telegram] send failed: {type(e).__name__}{_reason(e)}")
        return False


def _reason(e: Exception) -> str:
    """Telegram's own explanation of an HTTP error, e.g. ' (400 Bad Request: message is too long)'."""
    if not isinstance(e, urllib.error.HTTPError):
        return ""
    try:
        return f" ({e.code} {json.loads(e.read().decode()).get('description', '')})"
    except Exception:
        return f" ({e.code})"
