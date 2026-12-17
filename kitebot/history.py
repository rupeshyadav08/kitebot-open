"""Download about a year of Nifty 50 index 5-minute candles from Angel One's historical-data API
(read-only) into reports/history/NIFTY_5m.csv, so the backtest can run on more than Yahoo's 60 days.
Skips the download when the file is already up to date."""
from __future__ import annotations

import os
import time as _time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

INDEX_TOKENS = {"NIFTY": "99926000"}
DAYS = int(os.environ.get("HISTORY_DAYS", "400"))
CHUNK = 30          # days per request (Angel allows up to 100 for 5-minute candles)


def fetch(out_dir: Path = Path("reports/history"), today: date | None = None, api=None) -> dict:
    today = today or date.today()
    out_dir.mkdir(parents=True, exist_ok=True)
    res = {}
    for und, token in INDEX_TOKENS.items():
        p = out_dir / f"{und}_5m.csv"
        if p.exists():
            last = pd.read_csv(p, nrows=None, usecols=["date"])["date"].iloc[-1][:10]
            if last >= (today - timedelta(days=1)).isoformat() or (today - date.fromisoformat(last)).days < 3:
                res[und] = f"up to date ({last})"
                continue
        if api is None:
            from .angel_quotes import _login
            api = _login(os.environ.get("ANGEL_HIST_API_KEY") or os.environ["ANGEL_API_KEY"])
        rows, start = [], today - timedelta(days=DAYS)
        while start < today:
            end = min(start + timedelta(days=CHUNK), today)
            for attempt in range(3):
                try:
                    r = api.getCandleData({"exchange": "NSE", "symboltoken": token, "interval": "FIVE_MINUTE",
                                           "fromdate": f"{start} 09:15", "todate": f"{end} 15:30"})
                    rows += [x[:5] for x in ((r or {}).get("data") or [])]
                    break
                except Exception as e:      # rate limit or a network blip: wait and retry
                    print(f"[history] {und} {start}: {type(e).__name__}, retry {attempt + 1}")
                    _time.sleep(2 + 3 * attempt)
            _time.sleep(0.6)
            start = end + timedelta(days=1)
        if not rows:
            res[und] = "no data"
            continue
        df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close"])
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None) if pd.to_datetime(df["date"]).dt.tz is None \
            else pd.to_datetime(df["date"]).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        df = df.drop_duplicates("date").sort_values("date")
        df.to_csv(p, index=False)
        res[und] = f"{len(df)} bars {df['date'].iloc[0]:%Y-%m-%d}..{df['date'].iloc[-1]:%Y-%m-%d}"
    for und, msg in res.items():
        print(f"[history] {und}: {msg}")
    return res
