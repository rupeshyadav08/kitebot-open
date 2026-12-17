"""Daily Kite login and access-token handling.

Kite access tokens expire every day (around 6 AM IST), and the exchange rules require
API sessions to be logged out daily. Flow:
  1. `python -m kitebot login` opens the Kite login page in your browser.
  2. After you log in (with your own password + 2FA), Kite redirects to
     http://127.0.0.1:<port>/?request_token=... ; a tiny local server catches it.
  3. The request token is exchanged for an access token, saved to state/access_token.json
     with owner-only permissions (~/.kitebot/, never synced to GitHub). Nothing is sent anywhere except to Zerodha.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import webbrowser
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)
TOKEN_RESET = time(6, 0)  # Kite tokens are invalidated around 06:00 IST


def _need_keys(settings):
    if not settings.api_key or not settings.api_secret:
        raise SystemExit("KITE_API_KEY / KITE_API_SECRET missing. Copy .env.example to .env and fill them in.")


def _token_path(settings):
    """Outside the repo (state/ is synced to GitHub): ~/.kitebot/kite_token.json, owner-only."""
    from pathlib import Path
    p = Path(os.environ.get("KITE_TOKEN_FILE") or Path.home() / ".kitebot" / "kite_token.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    return p


def _session_start(now: datetime) -> datetime:
    today_reset = datetime.combine(now.date(), TOKEN_RESET)
    return today_reset if now >= today_reset else today_reset - timedelta(days=1)


def load_token(settings, now: datetime | None = None) -> str | None:
    p = _token_path(settings)
    if not p.exists():
        return None
    data = json.loads(p.read_text())
    saved = datetime.fromisoformat(data["saved_at"])
    if saved < _session_start(now or datetime.now()):
        return None  # expired
    return data["access_token"]


def save_token(settings, token: str):
    p = _token_path(settings)
    p.write_text(json.dumps({"access_token": token, "saved_at": datetime.now().isoformat(timespec="seconds")}))
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _catch_request_token(port: int, timeout: int = 180) -> str | None:
    box: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            box["token"] = (q.get("request_token") or [None])[0]
            ok = box["token"] and (q.get("status") or ["success"])[0] == "success"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h3>kitebot: login received. You can close this tab.</h3>" if ok
                             else b"<h3>kitebot: login failed.</h3>")

        def log_message(self, *a):  # keep the token out of console logs
            pass

    srv = HTTPServer(("127.0.0.1", port), H)
    srv.timeout = timeout
    th = threading.Thread(target=srv.handle_request, daemon=True)
    th.start()
    th.join(timeout + 5)
    srv.server_close()
    return box.get("token")


def login(settings) -> str:
    from kiteconnect import KiteConnect
    _need_keys(settings)
    kite = KiteConnect(api_key=settings.api_key)
    url = kite.login_url()
    print("Opening Kite login. If the browser doesn't open, visit:\n ", url)
    print(f"(Your Kite app's redirect URL must be http://127.0.0.1:{settings.redirect_port}/ )")
    webbrowser.open(url)
    req = _catch_request_token(settings.redirect_port)
    if not req:
        pasted = input("Didn't catch the redirect. Paste the full URL you were redirected to: ").strip()
        req = (parse_qs(urlparse(pasted).query).get("request_token") or [None])[0]
    if not req:
        raise SystemExit("No request_token found; login aborted.")
    sess = kite.generate_session(req, api_secret=settings.api_secret)
    save_token(settings, sess["access_token"])
    print(f"Logged in as {sess.get('user_id', '?')}. Token saved for today.")
    return sess["access_token"]


def get_kite(settings, required: bool = True):
    """Return an authenticated KiteConnect client, or None if not logged in and not required."""
    from kiteconnect import KiteConnect
    _need_keys(settings)
    token = load_token(settings)
    if not token:
        if required:
            raise SystemExit("No valid Kite session for today. Run: python -m kitebot login")
        return None
    kite = KiteConnect(api_key=settings.api_key)
    kite.set_access_token(token)
    kite.profile()  # fails fast if the token was revoked
    return kite


def logout(settings):
    """Invalidate today's token (daily logout) and delete it locally."""
    token = load_token(settings)
    p = _token_path(settings)
    if token:
        try:
            from kiteconnect import KiteConnect
            k = KiteConnect(api_key=settings.api_key)
            k.set_access_token(token)
            k.invalidate_access_token(token)
        except Exception as e:  # still remove the local file
            log.warning("invalidate_access_token failed: %s", e)
    if p.exists():
        p.unlink()
    print("Logged out.")
