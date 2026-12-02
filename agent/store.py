"""Persistent state for the strategy agent.

One document holds everything the agent and the paper trader need:

    goal      the user's investing goal (text, risk profile, drawdown limit)
    mode      "approve" (default: proposals wait for a click) or "auto"
    paused    kill switch: when true, trading ticks do nothing
    active    the strategy version currently trading
    pending   the latest proposal awaiting approval (or None)
    history   every version ever applied, newest first (for audit + rollback)
    runs      summaries of recent agent runs

Backend: DynamoDB item ``pk = "agent_config"`` in ``STATE_TABLE`` when that env
var is set (same table and IAM permissions as the paper-trading state),
otherwise ``agent/agent_state.json``.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import threading

STATE_TABLE = os.environ.get("STATE_TABLE", "")
LOCAL_FILE = os.environ.get("AGENT_STATE_FILE", "agent/agent_state.json")
MAX_HISTORY = 50
MAX_RUNS = 30

_lock = threading.Lock()


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _default() -> dict:
    return {
        "goal": None,
        "mode": "approve",
        "paused": False,
        "active": {
            "version": 0,
            "strategy": {},       # overrides on top of config.STRATEGY
            "portfolio": {},      # overrides on top of config.PORTFOLIO
            "excluded": [],       # symbols the agent removed from the universe
            "applied_at": None,
            "applied_by": "default",
            "reason": "Default configuration from config.py",
        },
        "pending": None,
        "history": [],
        "runs": [],
    }


def load() -> dict:
    with _lock:
        doc = None
        if STATE_TABLE:
            import boto3

            item = boto3.resource("dynamodb").Table(STATE_TABLE).get_item(
                Key={"pk": "agent_config"}
            ).get("Item")
            doc = json.loads(item["data"]) if item else None
        elif os.path.exists(LOCAL_FILE):
            with open(LOCAL_FILE) as f:
                doc = json.load(f)
        base = _default()
        if doc:
            base.update(doc)
        return base


def save(doc: dict) -> None:
    doc = copy.deepcopy(doc)
    doc["history"] = doc.get("history", [])[:MAX_HISTORY]
    doc["runs"] = doc.get("runs", [])[:MAX_RUNS]
    with _lock:
        if STATE_TABLE:
            import boto3

            boto3.resource("dynamodb").Table(STATE_TABLE).put_item(
                Item={"pk": "agent_config", "data": json.dumps(doc, default=str)}
            )
            return
        os.makedirs(os.path.dirname(LOCAL_FILE) or ".", exist_ok=True)
        with open(LOCAL_FILE, "w") as f:
            json.dump(doc, f, indent=2, default=str)


def active_overrides() -> tuple[dict, dict, list[str], bool]:
    """(strategy overrides, portfolio overrides, excluded symbols, paused).

    Called on every trading tick; any failure falls back to defaults so a
    storage problem can never stop or corrupt trading.
    """
    try:
        doc = load()
    except Exception as exc:
        print(f"  [AGENT] could not load active config ({exc}); using defaults")
        return {}, {}, [], False
    a = doc.get("active") or {}
    return a.get("strategy", {}), a.get("portfolio", {}), a.get("excluded", []), bool(doc.get("paused"))


def apply_version(doc: dict, strategy: dict, portfolio: dict, excluded: list[str],
                  applied_by: str, reason: str, proposal_id: str | None = None) -> dict:
    """Make a new active version and push the old one onto history."""
    version = max([doc["active"].get("version", 0)] + [h.get("version", 0) for h in doc["history"]]) + 1
    new = {
        "version": version,
        "strategy": strategy,
        "portfolio": portfolio,
        "excluded": excluded,
        "applied_at": now_iso(),
        "applied_by": applied_by,
        "reason": reason,
        "proposal_id": proposal_id,
    }
    doc["history"].insert(0, doc["active"])
    doc["active"] = new
    return new
