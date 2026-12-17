"""Full-flow test outside market hours: `python -m kitebot test-flow [--at 14:30]`.

Replays today's (or the last trading day's) real 5-minute data as if the clock were --at,
with real Claude research, real feeds and real Telegram messages marked TEST. Uses separate
memory in test/state and test/reports, so the real paper accounts are never touched.
Runs one smart_bot tick, then prints a pass/fail summary.
"""
from __future__ import annotations

import shutil
import time
from datetime import datetime, time as dtime
from pathlib import Path

import pandas as pd


class _TestSettings:
    def __init__(self, s, root: Path):
        self._s, self._root = s, root

    def __getattr__(self, k):
        return getattr(self._s, k)

    @property
    def state_dir(self) -> Path:
        p = self._root / "state"; p.mkdir(parents=True, exist_ok=True); return p

    @property
    def reports_dir(self) -> Path:
        p = self._root / "reports"; p.mkdir(parents=True, exist_ok=True); return p

    @property
    def data_dir(self) -> Path:
        return self._s.data_dir


def _cut(frames: dict, now: datetime) -> dict:
    return {k: v[v.index <= pd.Timestamp(now)] for k, v in frames.items()}


def run(settings, at: str = "10:30") -> bool:
    """Replay today as smart_bot at --at: real downloads, real live-quote login (Angel/Kite), real Claude,
    Telegram marked TEST, separate test/ memory. Live quotes are the CURRENT prices (a test of the
    connection, not of the replayed time)."""
    from . import agent_run, brain_run, options_run
    from .kite_quotes import connect_any
    from .notify import send
    from .universe import load_universe
    root = settings.root / "test"
    shutil.rmtree(root, ignore_errors=True)
    ts = _TestSettings(settings, root)
    tagged = lambda text: send("🧪 <b>TEST (replay, not real)</b>\n" + text)
    brain_run.send = tagged
    ok = True

    t0 = time.time()
    ib, idd, vix = options_run.download(settings.data_dir, "")
    day = max(df.index[-1].date() for df in ib.values())
    now = datetime.combine(day, dtime.fromisoformat(at))
    syms, _ = load_universe(settings)
    from . import agent as A
    sb, sd = agent_run.download(syms + list(A.INDEX_ETFS), settings.data_dir, day.isoformat())
    print(f"[test-flow] replaying {day} as smart_bot at {now:%H:%M} IST (downloads {time.time() - t0:.1f}s, "
          f"{len(sb)} stocks, VIX {vix:.2f})")
    t1 = time.time()
    q = connect_any(settings, day)
    print(f"[test-flow] live quotes: {'connected (' + q.source + ')' if q else 'not connected, estimates'} ({time.time() - t1:.1f}s)")
    t2 = time.time()
    rep = brain_run.run(ts, now=now, fetch=lambda d: (_cut(sb, now), sd, _cut(ib, now), idd, vix), quotes=q, watch_on=False)
    print(f"[test-flow] smart_bot tick: {time.time() - t2:.1f}s, prices {rep.get('prices')}, Claude asked: "
          f"{bool(rep.get('asked'))}, opened {len(rep.get('opened', []))}, rejected {rep.get('rejected')}, "
          f"skipped: {rep.get('skipped', '-')}")
    bad = ("Claude call failed", "market closed", "no ANTHROPIC_API_KEY")
    ok &= not any(b in str(rep.get("skipped", "")) for b in bad) and bool(rep.get("asked"))

    from .feeds import collect
    _, status = collect()
    print("[test-flow] direct feeds: " + ", ".join(f"{k} {v}" for k, v in status.items()))
    tagged(f"smart_bot full-flow test {'passed' if ok else 'FAILED'} in {time.time() - t0:.0f}s "
           f"(replay of {day} at {now:%H:%M}, prices {rep.get('prices')}). Real paper account untouched.")
    print(f"[test-flow] {'PASS' if ok else 'FAIL'} in {time.time() - t0:.1f}s")
    return ok
