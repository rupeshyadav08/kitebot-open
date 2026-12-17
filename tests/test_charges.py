from kitebot.charges import leg_charges, round_trip


def test_delivery_round_trip_on_3000():
    c = round_trip(3000, 3000, "CNC")
    # STT 0.1% each side = 6, stamp 0.45, DP 15.34, exchange+sebi+gst ~0.22
    assert abs(c.stt - 6.0) < 1e-9
    assert abs(c.dp - 15.34) < 1e-9
    assert 21.5 < c.total < 22.5


def test_intraday_round_trip_on_3000():
    c = round_trip(3000, 3000, "MIS")
    assert abs(c.brokerage - 1.8) < 1e-9          # 0.03% x 2 legs
    assert abs(c.stt - 0.75) < 1e-9                # 0.025% sell only
    assert c.dp == 0
    assert 3.0 < c.total < 3.6


def test_intraday_brokerage_cap():
    assert leg_charges(1_000_000, "BUY", "MIS").brokerage == 20.0


def test_etf_rates_only_when_enabled():
    assert round_trip(3000, 3000, "CNC", "GOLDBEES", etf_tax_rates=True).stt == 0
    assert round_trip(3000, 3000, "CNC", "GOLDBEES").stt == 6.0
