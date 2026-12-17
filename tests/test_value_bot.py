from datetime import date
from types import SimpleNamespace

from kitebot import value_bot as V
from kitebot.value_bot import State, VBuy, VPlan, VSell, run_once, screen

FUNDS = {
    "GOOD": {"currentPrice": 100.0, "trailingEps": 8.0, "bookValue": 60.0, "trailingPE": 12.5, "priceToBook": 1.67,
             "returnOnEquity": 0.18, "debtToEquity": 30.0, "trailingAnnualDividendYield": 0.02, "sector": "Industrials"},
    "PRICEY": {"currentPrice": 500.0, "trailingEps": 5.0, "bookValue": 20.0, "returnOnEquity": 0.30,
               "debtToEquity": 10.0, "trailingAnnualDividendYield": 0.01, "sector": "Technology"},
    "DEBT": {"currentPrice": 50.0, "trailingEps": 5.0, "bookValue": 40.0, "returnOnEquity": 0.15,
             "debtToEquity": 250.0, "trailingAnnualDividendYield": 0.02, "sector": "Utilities"},
    "BANK": {"currentPrice": 80.0, "trailingEps": 8.0, "bookValue": 70.0, "returnOnEquity": 0.14,
             "debtToEquity": 600.0, "dividendYield": 1.5, "sector": "Financial Services"},
    "LOSS": {"currentPrice": 40.0, "trailingEps": -2.0, "bookValue": 30.0},
}


class U:
    input_tokens = output_tokens = 1


class Resp:
    def __init__(self, parsed=None):
        self.stop_reason, self.content, self.parsed_output, self.usage = "end_turn", [], parsed, U()


class Client:
    def __init__(self, plans):
        outer = self
        self.plans, self.calls = list(plans), 0

        class M:
            def create(self, **kw):
                outer.calls += 1
                return Resp()

            def parse(self, **kw):
                return Resp(outer.plans.pop(0) if outer.plans else VPlan())
        self.messages = M()


def test_screen_keeps_cheap_quality_and_banks():
    got = [r["symbol"] for r in screen(FUNDS)]
    assert got == ["BANK", "GOOD"] or set(got) == {"GOOD", "BANK"}
    g = next(r for r in screen(FUNDS) if r["symbol"] == "GOOD")
    assert g["graham_number"] == round((22.5 * 8 * 60) ** 0.5, 1) and g["margin_of_safety_pct"] > 0
    assert next(r for r in screen(FUNDS) if r["symbol"] == "BANK")["dividend_yield_pct"] == 1.5


def test_buys_only_screened_and_caps_size():
    st = State()
    closes = {s: f["currentPrice"] for s, f in FUNDS.items()}
    plan = VPlan(buys=[VBuy(symbol="GOOD", weight_pct=50, thesis="cheap", sell_if="x"),
                       VBuy(symbol="PRICEY", weight_pct=10, thesis="great co", sell_if="x")])
    rep = run_once(st, list(FUNDS), closes, date(2026, 11, 5), lambda: FUNDS, client=Client([plan]))
    assert [b["symbol"] for b in rep["bought"]] == ["GOOD"]
    assert st.positions["GOOD"]["qty"] * 100 <= 0.15 * 30000
    assert rep["rejected"][0][0] == "PRICEY"


def test_weekly_review_and_sell():
    st = State()
    closes = {s: f["currentPrice"] for s, f in FUNDS.items()}
    run_once(st, list(FUNDS), closes, date(2026, 11, 5), lambda: FUNDS,
             client=Client([VPlan(buys=[VBuy(symbol="GOOD", weight_pct=10, thesis="t", sell_if="s")])]))
    cl = Client([])
    rep = run_once(st, list(FUNDS), {**closes, "GOOD": 120.0}, date(2026, 11, 6), lambda: FUNDS, client=cl)
    assert cl.calls == 0 and not rep["reviewed"] and st.marks["GOOD"] == 120.0      # same week: no Claude call
    rep = run_once(st, list(FUNDS), {**closes, "GOOD": 150.0}, date(2026, 11, 9), lambda: FUNDS,
                   client=Client([VPlan(sells=[VSell(symbol="GOOD", reason="price far above value")])]))
    assert rep["reviewed"] and rep["sold"][0]["net"] > 0 and not st.positions


def test_run_writes_state(tmp_path, monkeypatch):
    from kitebot import value_run as R
    monkeypatch.setattr(R, "send", lambda t: True)
    monkeypatch.setattr(R, "load_universe", lambda s: (list(FUNDS), "test"))
    s = SimpleNamespace(state_dir=tmp_path, reports_dir=tmp_path, data_dir=tmp_path)
    R.run(s, client=Client([VPlan(buys=[VBuy(symbol="GOOD", weight_pct=10, thesis="t", sell_if="s")])]),
          closes_fn=lambda syms: {k: FUNDS[k]["currentPrice"] for k in syms}, funds_ticker=lambda sym: FUNDS[sym])
    assert (tmp_path / "value.json").exists() and (tmp_path / "value_trades.json").exists()
    assert "GOOD" in V.load_state(tmp_path / "value.json").positions
