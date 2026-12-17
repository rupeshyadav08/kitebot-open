"""SQLite journal of signals, orders and closed trades, plus the daily P&L report."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (ts TEXT, mode TEXT, strategy TEXT, symbol TEXT, action TEXT,
    ref_price REAL, stop REAL, target REAL, qty INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS orders (ts TEXT, mode TEXT, order_id TEXT, symbol TEXT, side TEXT, qty INTEGER,
    price REAL, order_type TEXT, variety TEXT, status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS trades (ts_open TEXT, ts_close TEXT, mode TEXT, strategy TEXT, symbol TEXT, side INTEGER,
    qty INTEGER, entry REAL, exit REAL, gross REAL, charges REAL, net REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS equity (ts TEXT, mode TEXT, equity REAL, cash REAL, note TEXT);
"""


class Journal:
    def __init__(self, path: Path, mode: str, strategy: str):
        self.path, self.mode, self.strategy = path, mode, strategy
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        return sqlite3.connect(self.path)

    @staticmethod
    def _now():
        return datetime.now().isoformat(timespec="seconds")

    def signal(self, symbol, action, ref_price=None, stop=None, target=None, qty=None, note="", ts=None):
        with self._conn() as c:
            c.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (str(ts or self._now()), self.mode, self.strategy, symbol, action, ref_price, stop, target, qty, note))

    def order(self, order_id, symbol, side, qty, price, order_type, variety, status, note=""):
        with self._conn() as c:
            c.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (self._now(), self.mode, str(order_id), symbol, side, qty, price, order_type, variety, status, note))

    def trade(self, t):
        with self._conn() as c:
            c.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (str(t.entry_time), str(t.exit_time), self.mode, self.strategy, t.symbol, t.side, t.qty,
                       t.entry_price, t.exit_price, t.gross, t.charges, t.net, t.reason))

    def equity(self, equity, cash, note="", ts=None):
        with self._conn() as c:
            c.execute("INSERT INTO equity VALUES (?,?,?,?,?)",
                      (str(ts or self._now()), self.mode, equity, cash, note or self.strategy))


def daily_report(db: Path, mode: str, day: date | None = None, out_dir: Path | None = None) -> str:
    day = day or date.today()
    d = day.isoformat()
    with sqlite3.connect(db) as c:
        trades = pd.read_sql_query("SELECT * FROM trades WHERE mode=? AND substr(ts_close,1,10)=?", c, params=(mode, d))
        sigs = pd.read_sql_query("SELECT * FROM signals WHERE mode=? AND substr(ts,1,10)=?", c, params=(mode, d))
        eq = pd.read_sql_query("SELECT * FROM equity WHERE mode=? ORDER BY ts", c, params=(mode,))
        alltr = pd.read_sql_query("SELECT * FROM trades WHERE mode=?", c, params=(mode,))
    lines = [f"# Daily P&L report: {d} ({mode})", ""]
    if not eq.empty:
        last = eq.iloc[-1]
        lines.append(f"Equity (latest): Rs {last['equity']:.2f}  cash: Rs {last['cash']:.2f}")
    lines += [f"Signals today: {len(sigs)}", f"Trades closed today: {len(trades)}"]
    if not trades.empty:
        lines += [f"Gross P&L: Rs {trades['gross'].sum():.2f}", f"Charges:   Rs {trades['charges'].sum():.2f}",
                  f"Net P&L:   Rs {trades['net'].sum():.2f}", "",
                  trades[["symbol", "side", "qty", "entry", "exit", "net", "reason"]].to_string(index=False)]
    if not alltr.empty:
        wins = (alltr["net"] > 0).mean()
        lines += ["", f"All-time: {len(alltr)} trades, win rate {wins:.0%}, net Rs {alltr['net'].sum():.2f}, "
                      f"charges Rs {alltr['charges'].sum():.2f}"]
    text = "\n".join(lines)
    if out_dir:
        (out_dir / f"report_{mode}_{d}.md").write_text(text + "\n")
    return text


def compare(db: Path, mode: str = "paper", out_dir: Path | None = None) -> str:
    """Side-by-side results of every strategy run in `mode` (e.g. rules bot vs claude_picks)."""
    with sqlite3.connect(db) as c:
        eq = pd.read_sql_query("SELECT * FROM equity WHERE mode=? ORDER BY ts", c, params=(mode,))
        tr = pd.read_sql_query("SELECT * FROM trades WHERE mode=?", c, params=(mode,))
    names = sorted(set(eq["note"].dropna()) | set(tr["strategy"].dropna()))
    lines = [f"# {mode.title()} comparison, {date.today().isoformat()}", "",
             "| Strategy | Since | Equity (Rs) | Return | Closed trades | Win rate | Net P&L (Rs) | Charges (Rs) |",
             "|---|---|---|---|---|---|---|---|"]
    for n in names:
        e = eq[eq["note"] == n]
        t = tr[tr["strategy"] == n]
        if e.empty:
            lines.append(f"| {n} | - | - | - | {len(t)} | - | - | - |")
            continue
        first, last = e.iloc[0], e.iloc[-1]
        ret = f"{(last['equity'] / first['equity'] - 1) * 100:+.2f}%" if first["equity"] else "-"
        win = f"{(t['net'] > 0).mean():.0%}" if len(t) else "-"
        lines.append(f"| {n} | {str(first['ts'])[:10]} | {last['equity']:.2f} | {ret} | {len(t)} | {win} | "
                     f"{t['net'].sum():.2f} | {t['charges'].sum():.2f} |")
    lines += ["", "claude_picks results do NOT include the Claude API cost; subtract it (see your usage page)."]
    text = "\n".join(lines)
    if out_dir:
        (out_dir / f"compare_{mode}_{date.today().isoformat()}.md").write_text(text + "\n")
    return text
