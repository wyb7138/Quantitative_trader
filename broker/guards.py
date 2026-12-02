"""Pre-trade checks applied to every order before it reaches a broker.

These limits are deliberately conservative and configured by env vars so they
can't be loosened from the web UI:

    BROKER_MAX_ORDER_USD     largest single order (default 500)
    BROKER_MAX_DAILY_ORDERS  orders per UTC day (default 20)
    BROKER_ALLOWED_SYMBOLS   comma list; default = config.UNIVERSE
"""

from __future__ import annotations

import datetime as dt
import os

from broker.base import OrderRejected
from config import UNIVERSE

_daily: dict[str, int] = {}


def max_order_usd() -> float:
    return float(os.environ.get("BROKER_MAX_ORDER_USD", "500"))


def check_order(symbol: str, qty: int, side: str, ref_price: float, paused: bool) -> None:
    if paused:
        raise OrderRejected("Trading is paused (kill switch).")
    if side not in ("buy", "sell"):
        raise OrderRejected(f"Unknown side {side!r}.")
    if qty <= 0:
        raise OrderRejected("Quantity must be positive.")
    allowed = [s.strip().upper() for s in os.environ.get("BROKER_ALLOWED_SYMBOLS", "").split(",") if s.strip()]
    if symbol not in (allowed or UNIVERSE):
        raise OrderRejected(f"{symbol} is not on the allowed list.")
    notional = qty * ref_price
    if side == "buy" and notional > max_order_usd():
        raise OrderRejected(f"Order ${notional:,.2f} exceeds BROKER_MAX_ORDER_USD ${max_order_usd():,.2f}.")
    day = dt.datetime.now(dt.timezone.utc).date().isoformat()
    limit = int(os.environ.get("BROKER_MAX_DAILY_ORDERS", "20"))
    if _daily.get(day, 0) >= limit:
        raise OrderRejected(f"Daily order limit ({limit}) reached.")
    _daily[day] = _daily.get(day, 0) + 1
