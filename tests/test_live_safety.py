"""The order code against a pretend broker that misbehaves in every way we know (Dec 2026)."""
from datetime import datetime, timedelta

import pytest

from kitebot import angel_orders as AO
from kitebot import brain_run, live_shadow as LS
from kitebot.sim_broker import SimBroker

K = ("NIFTY", "2026-12-22", 25600.0, "CE")
BY_KEY = {K: {"symbol": "NIFTY22DEC2625600CE", "token": "7"}}
NOW = datetime(2026, 12, 21, 10, 0)


class Q:
    by_key = BY_KEY

    def __init__(self, bid=160.0):
        self.bid = bid

    def prices(self, ks):
        return {k: {"bid": self.bid, "ask": self.bid + 1, "last": self.bid} for k in ks}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("KITEBOT_KILL_FILE", str(tmp_path / "KILL"))


@pytest.mark.parametrize("move", [0, 30, -30, -90])
@pytest.mark.parametrize("name", list(LS.CASES))
def test_every_failure_case_ends_flat_and_never_short(tmp_path, name, move):
    q = Q()
    c = LS.Case(name, tmp_path, q, BY_KEY, K, sleep=lambda s: None)
    c.buy(NOW)
    q.bid += move
    assert c.exit(NOW + timedelta(minutes=15)) == ""


def mk(tmp_path, api, alerts=None):
    o = AO.Orders(api, BY_KEY, tmp_path / "s.json", tmp_path, live=True, alert=(alerts if alerts is not None else []).append)
    o.sleep = lambda s: None
    return o


PAPER = {"O1": {"stop": 100.0, "lots": 1, "opened": "2026-12-21T10:00"}}
rec = lambda o, paper, q, closed=(), now=NOW: o.reconcile(now, paper, q, list(closed), lambda p: K)


def test_failed_buy_is_reported_once_and_not_retried(tmp_path):
    alerts, api = [], SimBroker(Q(), BY_KEY, faults=["buy_never_fills"])
    for _ in range(3):
        rec(mk(tmp_path, api, alerts), PAPER, api.q)
    assert len(api.sent) == 1 and len(alerts) == 1


def test_stop_filled_while_paper_still_holds_is_not_bought_again(tmp_path):
    api = SimBroker(Q(), BY_KEY)
    rec(mk(tmp_path, api), PAPER, api.q)
    api.fill_stop()
    for _ in range(2):
        rec(mk(tmp_path, api), PAPER, api.q)
    assert api.net() == 0 and len(api.sent) == 2


def test_paper_record_lost_sells_the_real_position(tmp_path):
    api = SimBroker(Q(), BY_KEY)
    rec(mk(tmp_path, api), PAPER, api.q)
    rec(mk(tmp_path, api), {}, api.q)
    assert api.net() == 0 and api.min_net == 0 and api.live_stops() == 0


def test_price_falls_through_the_stop_limit_then_it_is_sold_lower(tmp_path):
    api = SimBroker(Q(), BY_KEY)
    rec(mk(tmp_path, api), PAPER, api.q)
    api.q.bid = 50.0                             # below trigger 100 and limit 95
    rec(mk(tmp_path, api), PAPER, api.q)
    assert api.net() == 0 and api.min_net == 0


def test_no_buy_when_the_broker_cannot_be_read(tmp_path):
    api = SimBroker(Q(), BY_KEY, faults=["book_down"] * 3)
    rec(mk(tmp_path, api), PAPER, api.q)
    assert api.sent == []


def test_broker_down_during_exit_keeps_position_and_finishes_later(tmp_path):
    alerts, api = [], SimBroker(Q(), BY_KEY)
    rec(mk(tmp_path, api), PAPER, api.q)
    api.faults = ["book_down"] * 3
    o = mk(tmp_path, api, alerts)
    rec(o, {}, api.q, [{"id": "O1", "exit": 160.0, "exit_reason": "target"}])
    assert o.state["pos"] and api.net() == 65 and alerts
    rec(mk(tmp_path, api), {}, api.q)
    assert api.net() == 0 and api.min_net == 0


def test_late_paper_trade_is_not_chased(tmp_path):
    api = SimBroker(Q(), BY_KEY)
    rec(mk(tmp_path, api), PAPER, api.q, now=NOW + timedelta(minutes=30))
    assert api.sent == []


def test_login_failure_sends_nothing_and_keeps_the_record(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from kitebot import angel_quotes
    monkeypatch.setenv("ANGEL_LIVE_ORDERS", "true")
    monkeypatch.setenv("ANGEL_TRADE_API_KEY", "x")
    monkeypatch.setenv("KITEBOT_LIVE_DIR", str(tmp_path / "live"))
    monkeypatch.setattr(brain_run.time_mod, "sleep", lambda s: None)
    api, told = SimBroker(Q(), BY_KEY), []
    monkeypatch.setattr(brain_run, "send", told.append)
    monkeypatch.setattr(AO._time, "sleep", lambda s: None)
    monkeypatch.setattr(angel_quotes, "trade_login", lambda: api)
    s = NS(state_dir=tmp_path / "state", reports_dir=tmp_path / "reports")
    pos = {**PAPER["O1"], "underlying": "NIFTY", "expiry": K[1], "strike": K[2], "kind": "CE"}
    brain_run.live_mirror(s, Q())(NS(options={"O1": pos}), [], NOW)
    assert api.net() == 65 and (tmp_path / "live" / "angel_live.json").exists()

    def down():
        raise RuntimeError("login refused")
    monkeypatch.setattr(angel_quotes, "trade_login", down)
    brain_run.live_mirror(s, Q())(NS(options={}), [{"id": "O1", "exit": 160.0, "exit_reason": "target"}], NOW)
    assert api.net() == 65 and any("login failed" in t for t in told)
    monkeypatch.setattr(angel_quotes, "trade_login", lambda: api)
    brain_run.live_mirror(s, Q())(NS(options={}), [], NOW)
    assert api.net() == 0 and api.min_net == 0


def test_slow_quotes_reuse_and_retry():
    calls, now = [], [0.0]

    class Flaky(Q):
        expiry = None

        def prices(self, ks):
            calls.append(now[0])
            return {} if len(calls) == 1 else super().prices(ks)

    def sleep(s):
        now[0] += s
    q = LS.SlowQuotes(Flaky(), clock=lambda: now[0], sleep=sleep)
    assert q.prices([K])[K]["bid"] == 160.0 and q.prices([K])
    assert len(calls) == 2 and calls[1] - calls[0] >= 1.0
