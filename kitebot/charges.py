"""Zerodha NSE equity charge model.

Rates from https://zerodha.com/charges, checked 2026-11-01. Re-check them before
trusting any backtest, and compare against your first real contract note.
"""
from __future__ import annotations

from dataclasses import dataclass

RATES_AS_OF = "2026-11-01"
SOURCE = "https://zerodha.com/charges"

EXCHANGE_TXN_NSE = 0.0000307      # 0.00307%
SEBI_FEE = 10 / 1e7               # Rs 10 per crore
GST = 0.18                        # on brokerage + SEBI fee + exchange charges
DP_CHARGE_PER_SCRIP = 15.34       # per scrip per day sold from demat (CNC sells), incl. GST

# product -> rates
CNC = {"brokerage_pct": 0.0, "brokerage_cap": 0.0, "stt_buy": 0.001, "stt_sell": 0.001, "stamp_buy": 0.00015}
MIS = {"brokerage_pct": 0.0003, "brokerage_cap": 20.0, "stt_buy": 0.0, "stt_sell": 0.00025, "stamp_buy": 0.00003}

# Equity-oriented ETF units: STT 0.001% on delivery sell only. Gold/liquid ETFs: no STT.
# These are applied only when ETF_TAX_RATES=true; the default (equity rates) is conservative.
ETF_STT = {"equity_etf": (0.0, 0.00001), "non_equity_etf": (0.0, 0.0)}
INSTRUMENT_TYPES = {
    "NIFTYBEES": "equity_etf", "JUNIORBEES": "equity_etf", "BANKBEES": "equity_etf",
    "MON100": "equity_etf", "GOLDBEES": "non_equity_etf", "SILVERBEES": "non_equity_etf",
    "LIQUIDBEES": "non_equity_etf",
}


@dataclass
class Charges:
    brokerage: float = 0.0
    stt: float = 0.0
    exchange: float = 0.0
    sebi: float = 0.0
    stamp: float = 0.0
    gst: float = 0.0
    dp: float = 0.0

    @property
    def total(self) -> float:
        return self.brokerage + self.stt + self.exchange + self.sebi + self.stamp + self.gst + self.dp

    def __add__(self, o: "Charges") -> "Charges":
        return Charges(*(getattr(self, f) + getattr(o, f) for f in self.__dataclass_fields__))


def leg_charges(value: float, side: str, product: str = "CNC", symbol: str | None = None,
                etf_tax_rates: bool = False) -> Charges:
    """Charges for one executed order leg. side is 'BUY' or 'SELL'. value is price*qty."""
    value = abs(value)
    if value == 0:
        return Charges()
    product = product.upper()
    r = CNC if product == "CNC" else MIS
    side = side.upper()
    brokerage = min(value * r["brokerage_pct"], r["brokerage_cap"]) if r["brokerage_cap"] else 0.0
    stt_rate = r["stt_buy"] if side == "BUY" else r["stt_sell"]
    if etf_tax_rates and product == "CNC" and symbol:
        itype = INSTRUMENT_TYPES.get(symbol.upper())
        if itype in ETF_STT:
            stt_rate = ETF_STT[itype][0 if side == "BUY" else 1]
    stt = value * stt_rate
    exchange = value * EXCHANGE_TXN_NSE
    sebi = value * SEBI_FEE
    stamp = value * r["stamp_buy"] if side == "BUY" else 0.0
    gst = GST * (brokerage + exchange + sebi)
    dp = DP_CHARGE_PER_SCRIP if (product == "CNC" and side == "SELL") else 0.0
    return Charges(brokerage, stt, exchange, sebi, stamp, gst, dp)


def round_trip(buy_value: float, sell_value: float, product: str = "CNC", symbol: str | None = None,
               etf_tax_rates: bool = False) -> Charges:
    return (leg_charges(buy_value, "BUY", product, symbol, etf_tax_rates)
            + leg_charges(sell_value, "SELL", product, symbol, etf_tax_rates))
