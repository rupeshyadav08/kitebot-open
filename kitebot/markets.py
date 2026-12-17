"""NSE session times (IST). Exchange holidays are NOT modelled: check the NSE holiday list."""
from datetime import datetime, time

OPEN, CLOSE = time(9, 15), time(15, 30)
MIS_SQUARE_OFF = time(15, 15)   # bot flattens MIS itself before Zerodha's auto square-off (Rs 50 + GST/order)


def now_ist() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
    except Exception:
        return datetime.now()


def is_market_open(now: datetime | None = None) -> bool:
    now = now or now_ist()
    return now.weekday() < 5 and OPEN <= now.time() < CLOSE


def round_tick(price: float, tick: float = 0.05) -> float:
    """0.05 is a multiple of every NSE equity tick size, so it is always valid."""
    return round(round(price / tick) * tick, 2)
