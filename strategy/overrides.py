"""Temporarily override the module-level STRATEGY / PORTFOLIO config.

The signal, backtest and paper-trading engines read ``config.STRATEGY`` and
``config.PORTFOLIO`` directly.  Rather than threading parameters through every
function, callers wrap a run in ``config_overrides(...)``; the dicts are
restored afterwards, and a lock stops concurrent requests in one process from
seeing each other's parameters.
"""

import contextlib
import threading

from config import PORTFOLIO, STRATEGY

_lock = threading.RLock()


@contextlib.contextmanager
def config_overrides(strategy: dict | None = None, portfolio: dict | None = None):
    with _lock:
        saved_s, saved_p = dict(STRATEGY), dict(PORTFOLIO)
        STRATEGY.update(strategy or {})
        PORTFOLIO.update(portfolio or {})
        try:
            yield
        finally:
            STRATEGY.clear()
            STRATEGY.update(saved_s)
            PORTFOLIO.clear()
            PORTFOLIO.update(saved_p)
