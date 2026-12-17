"""Real NSE option prices from Kite Connect for the PAPER bots. Read-only: no orders are ever placed here.

Needs the paid Kite Connect plan, KITE_API_KEY / KITE_API_SECRET in ~/.kitebot.env and today's login
(see kite_login.py). When any of that is missing, `connect()` returns None and options_bot falls back
to its Black-Scholes estimates.

What it gives options_bot:
  - the real expiry dates from the NFO instrument list (holidays included)
  - bid / ask / last price for any NIFTY or BANKNIFTY option (buys fill at the ask, sells at the bid)
  - the option's own 5-minute candles, so stops and targets are checked against real prices
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, time
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)
NAMES = ("NIFTY", "BANKNIFTY")
EXPIRY_EXIT = time(15, 15)


def key(und: str, exp: date | str, strike: float, kind: str) -> tuple:
    return (und, exp if isinstance(exp, str) else exp.isoformat(), int(round(strike)), kind)


class Quotes:
    source = "kite"

    def __init__(self, kite, instruments: list[dict]):
        self.kite = kite
        self.by_key = {}
        self.expiries: dict[str, list[date]] = {u: [] for u in NAMES}
        self.lots: dict[str, int] = {}
        for r in instruments:
            if r.get("name") not in NAMES or r.get("instrument_type") not in ("CE", "PE"):
                continue
            exp = r["expiry"] if isinstance(r["expiry"], date) else date.fromisoformat(str(r["expiry"])[:10])
            self.by_key[key(r["name"], exp, float(r["strike"]), r["instrument_type"])] = r
            self.lots[r["name"]] = int(r.get("lot_size") or 0)
            if exp not in self.expiries[r["name"]]:
                self.expiries[r["name"]].append(exp)
        for u in NAMES:
            self.expiries[u].sort()

    # ---- contracts ----
    def expiry(self, und: str, today: date, now_t: time | None = None) -> date | None:
        """Nearest listed expiry; on expiry day after 15:15 the next one."""
        for e in self.expiries.get(und, []):
            if e > today or (e == today and (now_t is None or now_t < EXPIRY_EXIT)):
                return e
        return None

    def _sym(self, k: tuple) -> str | None:
        r = self.by_key.get(k)
        return f"NFO:{r['tradingsymbol']}" if r else None

    # ---- prices ----
    def prices(self, keys: list[tuple]) -> dict[tuple, dict]:
        """{key: {"bid", "ask", "last"}} for the contracts Kite knows; others are left out."""
        syms = {self._sym(k): k for k in keys if self._sym(k)}
        if not syms:
            return {}
        out = {}
        try:
            data = self.kite.quote(list(syms))
        except Exception as e:
            log.warning("kite quote failed: %s", type(e).__name__)
            return {}
        for s, q in (data or {}).items():
            k = syms.get(s)
            if k is None:
                continue
            last = float(q.get("last_price") or 0)
            depth = q.get("depth") or {}
            bid = float(((depth.get("buy") or [{}])[0]).get("price") or 0)
            ask = float(((depth.get("sell") or [{}])[0]).get("price") or 0)
            if last <= 0 and bid <= 0 and ask <= 0:
                continue
            out[k] = {"bid": bid or last, "ask": ask or last, "last": last or (bid + ask) / 2}
        return out

    def option_bars(self, k: tuple, start: datetime, end: datetime) -> pd.DataFrame | None:
        """The option's 5-minute candles (IST, naive index = bar start), or None."""
        r = self.by_key.get(k)
        if not r:
            return None
        try:
            rows = self.kite.historical_data(r["instrument_token"], start, end, "5minute")
        except Exception as e:
            log.warning("kite candles failed: %s", type(e).__name__)
            return None
        if not rows:
            return pd.DataFrame(columns=["open", "high", "low", "close"])
        df = pd.DataFrame(rows)
        idx = pd.to_datetime(df["date"])
        if getattr(idx.dt, "tz", None) is not None:
            idx = idx.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df.index = idx
        return df[["open", "high", "low", "close"]].astype(float)


def _instruments(kite, cache_dir: Path, today: date) -> list[dict]:
    p = cache_dir / f"kite_nfo_{today.isoformat()}.json"
    if p.exists():
        return json.loads(p.read_text())
    rows = [{k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in r.items()}
            for r in kite.instruments("NFO") if r.get("name") in NAMES and r.get("instrument_type") in ("CE", "PE")]
    cache_dir.mkdir(parents=True, exist_ok=True)
    for old in cache_dir.glob("kite_nfo_*.json"):
        old.unlink()
    p.write_text(json.dumps(rows))
    return rows


def connect(settings, today: date | None = None) -> Quotes | None:
    """Quotes when Kite keys are set and today's login is valid, else None (bots use estimates)."""
    if not getattr(settings, "api_key", None) or not getattr(settings, "api_secret", None):
        print("[kite] no KITE_API_KEY; option prices are estimates")
        return None
    from .auth import load_token
    token = load_token(settings)
    if not token:
        print("[kite] not logged in today; option prices are estimates (send /login to the Telegram bot)")
        return None
    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=settings.api_key)
        kite.set_access_token(token)
        q = Quotes(kite, _instruments(kite, settings.data_dir, today or date.today()))
        print(f"[kite] connected: real option prices ({len(q.by_key)} contracts)")
        return q
    except Exception as e:
        print(f"[kite] connect failed ({type(e).__name__}); option prices are estimates")
        return None


def connect_any(settings, today: date | None = None):
    """Angel One first (free live data), then Kite Connect, else None (estimates)."""
    from .angel_quotes import connect as angel
    return angel(settings, today) or connect(settings, today)
