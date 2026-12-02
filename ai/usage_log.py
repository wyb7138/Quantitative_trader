"""Anonymous usage + feedback log, used as evidence of real user testing.

Each event is one JSON line: timestamp, event type, and the event payload.
No IP addresses or personal data are stored.  Lines are written to
``AI_LOG_FILE`` (default ``ai_usage_log.jsonl``) and to the app logger, so on
AWS they also land in CloudWatch.
"""

import datetime
import json
import logging
import os
import threading
import uuid

LOG_FILE = os.environ.get("AI_LOG_FILE", "ai_usage_log.jsonl")
_lock = threading.Lock()
_logger = logging.getLogger("quant_trader.ai")


def log_event(event: str, **data) -> str:
    event_id = uuid.uuid4().hex[:10]
    row = {
        "id": event_id,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        **data,
    }
    line = json.dumps(row, default=str)
    _logger.info("AI_EVENT %s", line)
    try:
        with _lock, open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    return event_id


def read_events() -> list[dict]:
    try:
        with open(LOG_FILE, encoding="utf-8") as fh:
            return [json.loads(l) for l in fh if l.strip()]
    except (OSError, ValueError):
        return []


def summary() -> dict:
    events = read_events()
    runs = [e for e in events if e["event"] == "strategy_run"]
    fb = [e for e in events if e["event"] == "feedback"]
    rated = [e for e in fb if e.get("helpful") is not None]
    helpful = sum(1 for e in rated if e["helpful"])
    calls = [e for e in events if e["event"] == "llm_call"]
    month = datetime.date.today().strftime("%Y-%m")
    month_calls = [e for e in calls if str(e.get("ts", "")).startswith(month)]
    cost = lambda rows: round(sum(e.get("est_usd") or 0 for e in rows), 4)
    return {
        "llm_calls": len(calls),
        "est_cost_usd_total": cost(calls),
        "est_cost_usd_this_month": cost(month_calls),
        "agent_runs": sum(1 for e in events if e["event"] == "agent_run"),
        "strategy_runs": len(runs),
        "explanations": sum(1 for e in events if e["event"] == "explain"),
        "ratings": len(rated),
        "helpful_pct": round(100 * helpful / len(rated), 1) if rated else None,
        "comments": [e.get("comment") for e in fb if e.get("comment")][-20:],
        "recent_prompts": [e.get("prompt") for e in runs][-20:],
    }
