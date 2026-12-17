"""Stock universe for the stock_momentum strategy.

Order of preference:
1. data/universe_nifty100.csv  (written by `python -m kitebot universe --refresh`, official NSE list)
2. the bundled FALLBACK list below (Nifty 100 as remembered in late 2025; may be out of date)

Survivorship bias: backtesting today's Nifty 100 over past years only includes stocks that
survived and grew into the index, which flatters results. To remove it, add
data/universe_history.csv with columns symbol,start,end (end blank = still a member), built
from NSE's index reconstitution notices. The strategy then only ranks a stock on dates it was
actually a member.
"""
from __future__ import annotations

import csv
import io
import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)

NSE_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv"

FALLBACK = """ADANIENT ADANIPORTS APOLLOHOSP ASIANPAINT AXISBANK BAJAJ-AUTO BAJFINANCE BAJAJFINSV BEL BHARTIARTL
CIPLA COALINDIA DRREDDY EICHERMOT ETERNAL GRASIM HCLTECH HDFCBANK HDFCLIFE HEROMOTOCO HINDALCO HINDUNILVR
ICICIBANK INDUSINDBK INFY ITC JIOFIN JSWSTEEL KOTAKBANK LT M&M MARUTI NESTLEIND NTPC ONGC POWERGRID RELIANCE
SBILIFE SBIN SHRIRAMFIN SUNPHARMA TATACONSUM TATAMOTORS TATASTEEL TCS TECHM TITAN TRENT ULTRACEMCO WIPRO
ABB ADANIENSOL ADANIGREEN ADANIPOWER AMBUJACEM BAJAJHLDNG BANKBARODA BOSCHLTD BPCL BRITANNIA CANBK CGPOWER
CHOLAFIN DABUR DIVISLAB DLF DMART GAIL GODREJCP HAL HAVELLS HINDZINC ICICIGI ICICIPRULI INDHOTEL INDIGO IOC
IRFC JINDALSTEL JSWENERGY LICI LODHA LTIM MOTHERSON NAUKRI PFC PIDILITIND PNB RECLTD SHREECEM SIEMENS SWIGGY
TATAPOWER TORNTPHARM TVSMOTOR UNITDSPR VBL VEDL ZYDUSLIFE""".split()


def universe_file(settings) -> Path:
    return settings.data_dir / "universe_nifty100.csv"


def load_universe(settings=None) -> tuple[list[str], str]:
    """Return (symbols, source description)."""
    if settings is not None:
        f = universe_file(settings)
        if f.exists():
            with open(f, newline="") as fh:
                syms = [r["Symbol"].strip() for r in csv.DictReader(fh) if r.get("Symbol")]
            if syms:
                return syms, f"official NSE list saved at {f}"
    return list(FALLBACK), "bundled fallback list (run `python -m kitebot universe --refresh` for the official one)"


def refresh_universe(settings) -> list[str]:
    """Download the current Nifty 100 list from NSE. Runs on YOUR computer (needs internet)."""
    import urllib.request
    req = urllib.request.Request(NSE_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv"})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    syms = [r["Symbol"].strip() for r in rows if r.get("Symbol")]
    if len(syms) < 90:
        raise RuntimeError(f"NSE list looks wrong ({len(syms)} symbols); not saved")
    f = universe_file(settings)
    f.write_text(text)
    return syms


def load_membership(settings=None) -> dict[str, list[tuple[pd.Timestamp, pd.Timestamp]]] | None:
    """Dated index membership from data/universe_history.csv, or None if not provided."""
    if settings is None:
        return None
    f = settings.data_dir / "universe_history.csv"
    if not f.exists():
        return None
    out: dict[str, list] = {}
    with open(f, newline="") as fh:
        for r in csv.DictReader(fh):
            start = pd.Timestamp(r["start"])
            end = pd.Timestamp(r["end"]) if r.get("end") else pd.Timestamp.max
            out.setdefault(r["symbol"].strip(), []).append((start, end))
    return out
