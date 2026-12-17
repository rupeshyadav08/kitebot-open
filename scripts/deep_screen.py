"""Read-only research: multi-year fundamentals for the Nifty 500 from Yahoo Finance.

Prints one compact JSON line per stock between markers, for long-term stock research.
No orders, no state. Run by .github/workflows/deep-screen.yml.
"""
from __future__ import annotations

import csv
import io
import json
import math
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import yfinance as yf

LISTS = ["https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
         "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"]


def universe(extra: list[str]) -> list[str]:
    for u in LISTS:
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/csv"})
            txt = urllib.request.urlopen(req, timeout=30).read().decode()
            syms = [r["Symbol"].strip() for r in csv.DictReader(io.StringIO(txt)) if r.get("Symbol")]
            if len(syms) > 400:
                print(f"universe: {len(syms)} from {u}", file=sys.stderr)
                return list(dict.fromkeys(syms + extra))
        except Exception as e:
            print(f"universe {u}: {e}", file=sys.stderr)
    sys.exit("could not load the Nifty 500 list")


def row(df, *names):
    if df is None or df.empty:
        return {}
    for n in names:
        if n in df.index:
            s = df.loc[n]
            return {str(k)[:10]: (None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v))
                    for k, v in s.items()}
    return {}


def one(sym: str) -> dict | None:
    for attempt in range(3):
        try:
            t = yf.Ticker(f"{sym}.NS")
            i = t.info or {}
            inc, bs, cf, q = t.income_stmt, t.balance_sheet, t.cashflow, t.quarterly_income_stmt
            return {
                "s": sym,
                "info": {k: i.get(k) for k in (
                    "longName", "sector", "industry", "currentPrice", "marketCap", "trailingPE", "priceToBook",
                    "returnOnEquity", "debtToEquity", "heldPercentInsiders", "fiftyTwoWeekHigh", "fiftyTwoWeekLow",
                    "trailingAnnualDividendYield", "revenueGrowth", "earningsGrowth", "52WeekChange", "fiftyDayAverage", "twoHundredDayAverage")},
                "rev": row(inc, "Total Revenue", "Operating Revenue"),
                "ni": row(inc, "Net Income", "Net Income Common Stockholders"),
                "ebit": row(inc, "EBIT", "Operating Income"),
                "ta": row(bs, "Total Assets"),
                "cl": row(bs, "Current Liabilities"),
                "debt": row(bs, "Total Debt"),
                "eq": row(bs, "Stockholders Equity", "Common Stock Equity"),
                "ocf": row(cf, "Operating Cash Flow"),
                "fcf": row(cf, "Free Cash Flow"),
                "qrev": row(q, "Total Revenue", "Operating Revenue"),
                "qni": row(q, "Net Income", "Net Income Common Stockholders"),
            }
        except Exception as e:
            err = e
            time.sleep(3 * (attempt + 1))
    print(f"{sym}: {type(err).__name__}", file=sys.stderr)
    return None


if __name__ == "__main__":
    extra = [s for s in (sys.argv[1] if len(sys.argv) > 1 else "").split(",") if s]
    syms = universe(extra)
    with ThreadPoolExecutor(6) as ex:
        out = [r for r in ex.map(one, syms) if r]
    print(f"fetched {len(out)} of {len(syms)}", file=sys.stderr)
    print("DEEP_JSON_START")
    for r in out:
        print(json.dumps(r, separators=(",", ":")))
    print("DEEP_JSON_END")
