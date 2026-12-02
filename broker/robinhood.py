"""Robinhood placeholder.

As of late 2026 Robinhood documents an official API only for crypto trading
(https://robinhood.com/us/en/support/articles/crypto-api/).  Stock and options
endpoints used by its apps are undocumented, and third-party wrappers rely on
reverse-engineered private APIs that can break or conflict with the account
agreement, so this project does not use them.

Paths to a real account, in order of preference:
  1. Alpaca (broker/alpaca.py): official stock API with a paper endpoint.
  2. Robinhood's official crypto API, if the strategy expands to crypto.
  3. A Robinhood stock adapter here, only if Robinhood publishes an official
     stock trading API.
"""

from broker.base import Broker, OrderRejected


class RobinhoodBroker(Broker):
    name = "robinhood"

    def submit_market_order(self, symbol, qty, side, client_order_id, ref_price):
        raise OrderRejected(
            "Robinhood has no official stock-trading API. Use BROKER=alpaca, "
            "or see broker/robinhood.py."
        )
