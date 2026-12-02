"""Broker interface shared by every backend."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class OrderRejected(Exception):
    """Raised by a guard or a broker when an order must not be sent."""


@dataclass
class OrderResult:
    broker: str
    symbol: str
    side: str
    qty: int
    status: str                 # "simulated" | "submitted" | "rejected" | "error"
    order_id: str | None = None
    live: bool = False
    detail: dict = field(default_factory=dict)


class Broker(ABC):
    name = "base"
    live = False                # True only when real money can move

    @abstractmethod
    def submit_market_order(self, symbol: str, qty: int, side: str,
                            client_order_id: str, ref_price: float) -> OrderResult: ...

    def get_account(self) -> dict:
        return {}

    def get_positions(self) -> dict[str, int]:
        return {}

    def is_market_open(self) -> bool | None:
        return None


class InternalBroker(Broker):
    """No external calls: the simulated ledger in paper_trader is the record."""

    name = "internal"

    def submit_market_order(self, symbol, qty, side, client_order_id, ref_price):
        return OrderResult(self.name, symbol, side, qty, "simulated", client_order_id)
