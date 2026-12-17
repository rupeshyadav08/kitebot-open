"""Real NSE option prices from Angel One SmartAPI for the PAPER bot. READ-ONLY: no order code exists here.

Use a SmartAPI "Market Feeds" (and optionally "Historical Data") app key, which cannot place orders.
Secrets live only in ~/.kitebot.env on the VM, typed there by you:
  ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_MPIN, ANGEL_TOTP_SECRET, optional ANGEL_HIST_API_KEY
Login is automatic each run (client code + MPIN + a TOTP code), the official SmartAPI flow.

Gives the same interface as kite_quotes.Quotes: expiry(), prices(), option_bars().
"""
from __future__ import annotations

import json
import logging
import time as _time
import os
import urllib.request
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd

from .kite_quotes import EXPIRY_EXIT, NAMES, key

log = logging.getLogger(__name__)
SCRIP_MASTER = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def _exp(s: str) -> date | None:
    for fmt in ("%d%b%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip().upper() if fmt == "%d%b%Y" else s.strip(), fmt).date()
        except (ValueError, AttributeError):
            continue
    return None


class Quotes:
    source = "angel"

    def __init__(self, api, instruments: list[dict], hist_api=None):
        self.api, self.hist = api, hist_api or api
        self.by_key: dict[tuple, dict] = {}
        self.expiries: dict[str, list[date]] = {u: [] for u in NAMES}
        for r in instruments:
            if r.get("name") not in NAMES or r.get("exch_seg") != "NFO" or r.get("instrumenttype") != "OPTIDX":
                continue
            sym = r.get("symbol", "")
            kind = "CE" if sym.endswith("CE") else "PE" if sym.endswith("PE") else None
            exp = _exp(r.get("expiry", ""))
            if not kind or not exp:
                continue
            strike = float(r["strike"]) / 100            # scrip master strikes are in paise
            self.by_key[key(r["name"], exp, strike, kind)] = r
            if exp not in self.expiries[r["name"]]:
                self.expiries[r["name"]].append(exp)
        for u in NAMES:
            self.expiries[u].sort()

    def expiry(self, und: str, today: date, now_t: time | None = None) -> date | None:
        for e in self.expiries.get(und, []):
            if e > today or (e == today and (now_t is None or now_t < EXPIRY_EXIT)):
                return e
        return None

    def prices(self, keys: list[tuple]) -> dict[tuple, dict]:
        tok = {str(self.by_key[k]["token"]): k for k in keys if k in self.by_key}
        out: dict[tuple, dict] = {}
        toks = list(tok)
        for i in range(0, len(toks), 50):                # API limit: 50 tokens per request
            try:
                r = self.api.getMarketData("FULL", {"NFO": toks[i:i + 50]})
            except Exception as e:
                log.warning("angel quote failed: %s", type(e).__name__)
                continue
            for q in ((r or {}).get("data") or {}).get("fetched", []) or []:
                k = tok.get(str(q.get("symbolToken")))
                if k is None:
                    continue
                last = float(q.get("ltp") or 0)
                depth = q.get("depth") or {}
                bid = float(((depth.get("buy") or [{}])[0]).get("price") or 0)
                ask = float(((depth.get("sell") or [{}])[0]).get("price") or 0)
                if last <= 0 and bid <= 0 and ask <= 0:
                    continue
                out[k] = {"bid": bid or last, "ask": ask or last, "last": last or (bid + ask) / 2}
                if float(q.get("high") or 0) > 0:
                    out[k]["high"] = float(q["high"])       # today's traded high so far
        return out

    def option_bars(self, k: tuple, start: datetime, end: datetime) -> pd.DataFrame | None:
        r = self.by_key.get(k)
        if not r:
            return None
        resp = None
        for attempt in range(3):                         # the candle API often fails once (rate limit); retry
            try:
                resp = self.hist.getCandleData({"exchange": "NFO", "symboltoken": str(r["token"]), "interval": "FIVE_MINUTE",
                                                "fromdate": start.strftime("%Y-%m-%d %H:%M"),
                                                "todate": end.strftime("%Y-%m-%d %H:%M")})
                break
            except Exception as e:
                log.warning("angel candles failed (try %d): %s", attempt + 1, type(e).__name__)
                if attempt == 2:
                    return None
                _time.sleep(1.5 * (attempt + 1))
        rows = (resp or {}).get("data") or []
        if not rows:
            return None if not (resp or {}).get("status", True) else pd.DataFrame(columns=["open", "high", "low", "close"])
        df = pd.DataFrame([x[:5] for x in rows], columns=["date", "open", "high", "low", "close"])
        idx = pd.to_datetime(df["date"])
        if getattr(idx.dt, "tz", None) is not None:
            idx = idx.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df.index = idx
        return df[["open", "high", "low", "close"]].astype(float)


def _instruments(cache_dir: Path, today: date, fetch=None) -> list[dict]:
    p = cache_dir / f"angel_nfo_{today.isoformat()}.json"
    if p.exists():
        return json.loads(p.read_text())
    if fetch is None:
        def fetch():
            with urllib.request.urlopen(SCRIP_MASTER, timeout=60) as r:
                return json.loads(r.read().decode())
    rows = [r for r in fetch() if r.get("name") in NAMES and r.get("exch_seg") == "NFO" and r.get("instrumenttype") == "OPTIDX"]
    cache_dir.mkdir(parents=True, exist_ok=True)
    for old in cache_dir.glob("angel_nfo_*.json"):
        old.unlink()
    p.write_text(json.dumps(rows))
    return rows


def _login(api_key: str):
    import pyotp
    from SmartApi import SmartConnect
    api = SmartConnect(api_key)
    r = api.generateSession(os.environ["ANGEL_CLIENT_CODE"], os.environ["ANGEL_MPIN"],
                            pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now())
    if not (r or {}).get("status"):
        raise RuntimeError(f"login refused: {(r or {}).get('message', '?')}")
    return api


def trade_login():
    """Login with the trading key. The SmartAPI library labels requests with a made-up public IP, so set the
    real one: ANGEL_PUBLIC_IP (the IP registered at Angel), or what the internet sees."""
    api = _login(os.environ["ANGEL_TRADE_API_KEY"])
    ip = os.environ.get("ANGEL_PUBLIC_IP")
    if not ip:
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as r:
            ip = r.read().decode().strip()
    api.clientPublicIp = api.clientPublicIP = ip
    return api


def connect(settings, today: date | None = None) -> Quotes | None:
    need = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_MPIN", "ANGEL_TOTP_SECRET")
    if not all(os.environ.get(k) for k in need):
        return None
    try:
        api = _login(os.environ["ANGEL_API_KEY"])
        hist = _login(os.environ["ANGEL_HIST_API_KEY"]) if os.environ.get("ANGEL_HIST_API_KEY") else api
        q = Quotes(api, _instruments(settings.data_dir, today or date.today()), hist)
        print(f"[angel] connected: real option prices ({len(q.by_key)} contracts)")
        return q
    except Exception as e:
        print(f"[angel] connect failed ({type(e).__name__}: {str(e)[:80]}); option prices are estimates")
        return None
