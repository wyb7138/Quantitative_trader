"""Broker abstraction: the path from simulated trading to a real account.

    BROKER=internal   (default) simulation only; the paper trader is the ledger
    BROKER=alpaca     mirror each simulated trade to Alpaca. Uses Alpaca's
                      paper endpoint unless live trading is explicitly enabled
    BROKER=robinhood  placeholder; see broker/robinhood.py for why

Every order passes through broker.guards before it reaches a broker.
"""

import os

from broker.base import Broker, OrderRejected, OrderResult


def get_broker() -> Broker:
    name = os.environ.get("BROKER", "internal").lower()
    if name == "alpaca":
        from broker.alpaca import AlpacaBroker
        return AlpacaBroker.from_env()
    if name == "robinhood":
        from broker.robinhood import RobinhoodBroker
        return RobinhoodBroker()
    from broker.base import InternalBroker
    return InternalBroker()


__all__ = ["Broker", "OrderRejected", "OrderResult", "get_broker"]
