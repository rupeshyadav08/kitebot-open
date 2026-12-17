"""Daily Kite login through Telegram, so the VM gets real option prices without a browser.

Kite tokens expire every morning (~6 AM IST) and Zerodha requires a manual login each day.
  - `kite-login-link` (8:22 run): if not logged in today, sends you the Kite login link on Telegram.
  - `kite-login-poll` (every minute, 8:00-14:59, from cron): reads new Telegram messages from your
    chat only. A message containing `request_token=...` (the address of the page Kite opens after login)
    is exchanged for today's access token, saved in ~/.kitebot/kite_token.json (owner-only).
    A "/login" message gets a fresh link.
The request token is single-use and worthless without KITE_API_SECRET, which stays on the VM.
Read-only use: the bots only read prices. Nothing here places orders.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

from .notify import send

TOKEN_RE = re.compile(r"request_token=([A-Za-z0-9]+)")


def _offset_path() -> Path:
    p = Path(os.environ.get("KITE_TOKEN_FILE") or Path.home() / ".kitebot" / "kite_token.json").parent / "telegram_offset"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _kite(settings):
    from kiteconnect import KiteConnect
    return KiteConnect(api_key=settings.api_key)


def link_text(settings) -> str:
    url = _kite(settings).login_url()
    return ("🔑 <b>Kite login for today's real option prices</b>\n"
            f'1. <a href="{url}">Log in to Kite</a>\n'
            "2. The page then fails to load. That is expected.\n"
            "3. Copy that page's address (it starts with http://127.0.0.1) and send it here.\n"
            "Paper trading only: the bot just reads prices. Send /login any time for a new link.")


def send_link(settings) -> bool:
    from .auth import load_token
    if not settings.api_key or not settings.api_secret:
        print("[kite] no KITE_API_KEY on this machine; skipping login link")
        return False
    if load_token(settings):
        print("[kite] already logged in today")
        return False
    return send(link_text(settings))


def _updates(token: str, offset: int, opener=None) -> list[dict]:
    q = urllib.parse.urlencode({"offset": offset, "timeout": 0, "allowed_updates": json.dumps(["message"])})
    with (opener or urllib.request.urlopen)(f"https://api.telegram.org/bot{token}/getUpdates?{q}", timeout=20) as r:
        data = json.loads(r.read().decode())
    return data.get("result", []) if data.get("ok") else []


def poll(settings, opener=None, kite=None) -> str:
    """One pass over new Telegram messages. Returns what happened (for logs and tests)."""
    from .auth import load_token, save_token
    tg, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tg or not chat or not settings.api_key or not settings.api_secret:
        return "not set up"
    op = _offset_path()
    offset = int(op.read_text() or 0) if op.exists() else 0
    try:
        ups = _updates(tg, offset, opener)
    except Exception as e:
        return f"telegram read failed ({type(e).__name__})"
    result = "nothing new"
    for u in ups:
        offset = max(offset, int(u["update_id"]) + 1)
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != str(chat):
            continue                                   # only your own chat counts
        text = m.get("text") or ""
        hit = TOKEN_RE.search(text)
        if hit:
            if load_token(settings):
                result = "already logged in"
                continue
            try:
                k = kite or _kite(settings)
                sess = k.generate_session(hit.group(1), api_secret=settings.api_secret)
                save_token(settings, sess["access_token"])
                send("✅ Kite connected for today. The paper bots now use real option prices.")
                result = "logged in"
            except Exception as e:
                send(f"❌ Kite login failed ({type(e).__name__}). The link may have expired: send /login for a new one.")
                result = f"login failed ({type(e).__name__})"
        elif text.strip().lower().startswith("/login"):
            if load_token(settings):
                send("✅ Kite is already connected for today.")
            else:
                send(link_text(settings))
            result = "sent link"
    op.write_text(str(offset))
    return result
