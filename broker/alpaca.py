"""Alpaca Trading API adapter (REST v2).

Defaults to Alpaca's PAPER endpoint, which uses a real broker API with
simulated money.  The live endpoint is used only when BOTH are set:

    ALPACA_LIVE=true
    ALLOW_LIVE_TRADING=I_UNDERSTAND_REAL_MONEY_IS_AT_RISK

Credentials come from Secrets Manager (BROKER_SECRET_ID, e.g.
"quant-trader/broker", JSON with ALPACA_KEY_ID / ALPACA_SECRET_KEY) or from
the env vars of the same names for local development.  Never hard-code keys.

Not yet tested against a real Alpaca account.
"""

from __future__ import annotations

import json
import os

import requests

from broker.base import Broker, OrderRejected, OrderResult

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
LIVE_ACK = "I_UNDERSTAND_REAL_MONEY_IS_AT_RISK"


def _credentials() -> tuple[str | None, str | None]:
    key, secret = os.environ.get("ALPACA_KEY_ID"), os.environ.get("ALPACA_SECRET_KEY")
    sid = os.environ.get("BROKER_SECRET_ID")
    if (not key or not secret) and sid:
        import boto3

        raw = boto3.client("secretsmanager").get_secret_value(SecretId=sid)["SecretString"]
        data = json.loads(raw)
        key, secret = data.get("ALPACA_KEY_ID"), data.get("ALPACA_SECRET_KEY")
    return key, secret


class AlpacaBroker(Broker):
    name = "alpaca"

    def __init__(self, key: str, secret: str, live: bool):
        self.live = live
        self.base = LIVE_URL if live else PAPER_URL
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    @classmethod
    def from_env(cls) -> "AlpacaBroker":
        key, secret = _credentials()
        if not key or not secret:
            raise OrderRejected("Alpaca credentials not configured.")
        wants_live = os.environ.get("ALPACA_LIVE", "").lower() == "true"
        live = wants_live and os.environ.get("ALLOW_LIVE_TRADING") == LIVE_ACK
        if wants_live and not live:
            print("  [BROKER] ALPACA_LIVE requested without ALLOW_LIVE_TRADING ack; using PAPER endpoint.")
        return cls(key, secret, live)

    def _get(self, path: str):
        r = self.s.get(self.base + path, timeout=15)
        r.raise_for_status()
        return r.json()

    def get_account(self) -> dict:
        a = self._get("/v2/account")
        return {k: a.get(k) for k in ("status", "cash", "buying_power", "equity", "trading_blocked")}

    def get_positions(self) -> dict[str, int]:
        return {p["symbol"]: int(float(p["qty"])) for p in self._get("/v2/positions")}

    def is_market_open(self) -> bool | None:
        try:
            return bool(self._get("/v2/clock").get("is_open"))
        except requests.RequestException:
            return None

    def submit_market_order(self, symbol, qty, side, client_order_id, ref_price):
        body = {"symbol": symbol, "qty": str(int(qty)), "side": side, "type": "market",
                "time_in_force": "day", "client_order_id": client_order_id[:48]}
        try:
            r = self.s.post(self.base + "/v2/orders", json=body, timeout=15)
        except requests.RequestException as exc:
            return OrderResult(self.name, symbol, side, qty, "error", live=self.live,
                               detail={"error": str(exc)})
        if r.status_code >= 400:
            return OrderResult(self.name, symbol, side, qty, "rejected", live=self.live,
                               detail={"status": r.status_code, "body": r.text[:300]})
        data = r.json()
        return OrderResult(self.name, symbol, side, qty, "submitted", data.get("id"), self.live,
                           {"broker_status": data.get("status")})
