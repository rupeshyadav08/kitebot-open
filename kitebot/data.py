"""Market data loaders. All return DataFrames indexed by naive IST timestamps with
columns open, high, low, close, volume.

- csv:      data/<SYMBOL>.csv with a date/datetime column. Works with anything you export.
- yfinance: free, unofficial Yahoo data (NSE symbols get a .NS suffix). Good enough for daily
            bars; intraday history is limited (~60 days of 5m) and may be delayed.
- kite:     Kite Connect historical API. Requires the PAID Connect plan (Personal has no data).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)
COLS = ["open", "high", "low", "close", "volume"]


def _clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=str.lower)
    df = df[[c for c in COLS if c in df.columns]].dropna(subset=["open", "high", "low", "close"])
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert("Asia/Kolkata").tz_localize(None)
    df.index = idx
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if "volume" not in df:
        df["volume"] = 0
    return df.astype(float)


def load_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    col = next(c for c in df.columns if c.lower() in ("date", "datetime", "timestamp", "time"))
    return _clean(df.set_index(col))


def fetch_yfinance(symbol: str, start: str | None, end: str | None, interval: str = "day") -> pd.DataFrame:
    import yfinance as yf
    iv = {"day": "1d", "5minute": "5m", "15minute": "15m", "minute": "1m"}[interval]
    kw = {"start": start, "end": end} if interval == "day" else {"period": "59d"}
    df = yf.download(f"{symbol}.NS", interval=iv, progress=False, auto_adjust=False, **kw)
    if df is None or df.empty:
        raise RuntimeError(f"yfinance returned no data for {symbol}.NS (blocked network or bad symbol?)")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return _clean(df)


_TOKENS: dict[str, int] = {}


def instrument_token(kite, symbol: str, exchange: str = "NSE") -> int:
    if not _TOKENS:
        for ins in kite.instruments(exchange):
            _TOKENS[ins["tradingsymbol"]] = ins["instrument_token"]
    return _TOKENS[symbol]


def fetch_kite(kite, symbol: str, start: str | None, end: str | None, interval: str = "day") -> pd.DataFrame:
    """Chunked historical fetch (Kite limits: ~2000 days per request for daily, 100 days for 5minute)."""
    token = instrument_token(kite, symbol)
    end_dt = pd.Timestamp(end) if end else pd.Timestamp.now()
    start_dt = pd.Timestamp(start) if start else end_dt - pd.Timedelta(days=3650 if interval == "day" else 59)
    step = timedelta(days=1900 if interval == "day" else 95)
    rows, cur = [], start_dt
    while cur < end_dt:
        nxt = min(cur + step, end_dt)
        rows += kite.historical_data(token, cur.to_pydatetime(), nxt.to_pydatetime(), interval)
        cur = nxt + timedelta(days=1)
    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError(f"Kite returned no data for {symbol}")
    return _clean(df.set_index("date"))


def drop_incomplete_bar(df: pd.DataFrame, interval: str, now: datetime | None = None) -> pd.DataFrame:
    """Never act on a bar that is still forming. Times are IST, whatever the machine's clock zone
    (GitHub's servers run on UTC, which would otherwise hide each day's bar until 21:00 IST)."""
    if now is None:
        from .markets import now_ist
        now = now_ist()
    if df.empty:
        return df
    last = df.index[-1]
    if interval == "day":
        if last.date() == now.date() and now.time() < datetime.strptime("15:30", "%H:%M").time():
            return df.iloc[:-1]
        return df
    minutes = int(interval.replace("minute", "") or 1)
    return df.iloc[:-1] if last + pd.Timedelta(minutes=minutes) > pd.Timestamp(now) else df


def load(settings, symbols, interval="day", start=None, end=None, kite=None, csv_dir: Path | None = None,
         skip_missing: bool = False):
    """skip_missing=True: a symbol that fails to load is logged and left out instead of stopping the run."""
    src = settings.data_source
    out, skipped = {}, []
    for s in symbols:
        try:
            _load_one(settings, src, s, interval, start, end, kite, csv_dir, out)
        except Exception as e:       # SystemExit (config errors) always propagates
            if not skip_missing:
                raise
            log.info("skipping %s: %s", s, e)
            skipped.append(s)
    if skipped:
        print(f"  no data for {len(skipped)} of {len(symbols)} symbols (left out): {' '.join(skipped[:15])}"
              f"{' ...' if len(skipped) > 15 else ''}")
    return out


def _load_one(settings, src, s, interval, start, end, kite, csv_dir, out):
    if src == "csv":
        out[s] = load_csv((csv_dir or settings.data_dir) / f"{s}.csv")
    elif src == "yfinance":
        out[s] = fetch_yfinance(s, start, end, interval)
    elif src == "kite":
        if kite is None:
            raise SystemExit("DATA_SOURCE=kite needs a logged-in session (run: python -m kitebot login)")
        out[s] = fetch_kite(kite, s, start, end, interval)
    else:
        raise SystemExit(f"Unknown DATA_SOURCE {src!r}")
    if start:
        out[s] = out[s][out[s].index >= pd.Timestamp(start)]
    if end:
        out[s] = out[s][out[s].index <= pd.Timestamp(end) + pd.Timedelta(days=1)]
