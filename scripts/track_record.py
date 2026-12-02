"""Summarise the paper-trading track record for the project write-up.

Pulls three kinds of evidence and writes them to ./track_record/:
  1. Trades       DynamoDB `quant-trades` (or local paper_trader files)
  2. Portfolio    DynamoDB `quant-paper-state` (or local portfolio_state.json)
  3. Uptime       CloudWatch `/quant/paper-trader` "tick_start" events, i.e. how
                  many times the scheduled Lambda actually ran, on how many days

Usage (from the repo root, with your AWS credentials configured):
    python scripts/track_record.py                 # AWS
    python scripts/track_record.py --local         # local JSON files only
    python scripts/track_record.py --no-prices     # skip yfinance lookups

Outputs:
    track_record/summary.json     every number printed below
    track_record/trades.csv       all trades, oldest first
    track_record/ticks_by_day.csv Lambda runs per day (AWS mode)

Every section degrades gracefully: if a permission is missing (e.g. your IAM
user cannot call logs:FilterLogEvents) that section is reported as unavailable
instead of crashing.
"""

from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import PAPER, PORTFOLIO  # noqa: E402

LOCAL_TRADES = "paper_trader/trades_log.json"
INITIAL = PORTFOLIO["initial_capital"]


# ── loaders ──────────────────────────────────────────────────────────────────

def _ts(t: dict) -> str:
    return str(t.get("time") or t.get("recorded_at") or t.get("date") or "")


def load_trades_dynamo(table_name: str, region: str) -> list[dict]:
    import boto3
    from boto3.dynamodb.conditions import Key

    table = boto3.resource("dynamodb", region_name=region).Table(table_name)
    kwargs = {"KeyConditionExpression": Key("pk").eq("TRADE")}
    items, resp = [], table.query(**kwargs)
    items += resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = table.query(ExclusiveStartKey=resp["LastEvaluatedKey"], **kwargs)
        items += resp.get("Items", [])
    return [json.loads(it["data"]) for it in items]


def load_state_dynamo(table_name: str, region: str) -> dict | None:
    import boto3

    resp = boto3.resource("dynamodb", region_name=region).Table(table_name).get_item(
        Key={"pk": "paper_state"}
    )
    return json.loads(resp["Item"]["data"]) if "Item" in resp else None


def load_local() -> tuple[list[dict], dict | None]:
    trades = []
    if os.path.exists(LOCAL_TRADES):
        with open(LOCAL_TRADES) as f:
            trades = json.load(f)
    state = None
    if os.path.exists(PAPER["portfolio_file"]):
        with open(PAPER["portfolio_file"]) as f:
            state = json.load(f)
    if not trades and state:
        trades = state.get("trades", [])
    return trades, state


def load_ticks(log_group: str, region: str) -> list[dt.datetime]:
    """Timestamps of every scheduled run (tick_start events)."""
    import boto3

    logs = boto3.client("logs", region_name=region)
    stamps, kwargs = [], {"logGroupName": log_group, "filterPattern": '"tick_start"'}
    while True:
        resp = logs.filter_log_events(**kwargs)
        stamps += [
            dt.datetime.fromtimestamp(e["timestamp"] / 1000, dt.timezone.utc)
            for e in resp.get("events", [])
        ]
        if "nextToken" not in resp:
            break
        kwargs["nextToken"] = resp["nextToken"]
    return sorted(stamps)


# ── analysis ─────────────────────────────────────────────────────────────────

def trade_stats(trades: list[dict]) -> dict:
    if not trades:
        return {"total_trades": 0}
    trades = sorted(trades, key=_ts)
    actions = collections.Counter(t.get("action") for t in trades)
    closed = [t for t in trades if t.get("action") in ("SELL", "STOP_LOSS")]
    wins = [t for t in closed if float(t.get("pnl") or 0) > 0]
    realized = sum(float(t.get("pnl") or 0) for t in closed)
    first, last = _ts(trades[0])[:10], _ts(trades[-1])[:10]
    days_with_trades = sorted({_ts(t)[:10] for t in trades})
    return {
        "total_trades": len(trades),
        "by_action": dict(actions),
        "first_trade": first,
        "last_trade": last,
        "calendar_days_span": (dt.date.fromisoformat(last) - dt.date.fromisoformat(first)).days + 1,
        "days_with_trades": len(days_with_trades),
        "symbols_traded": sorted({t.get("symbol") for t in trades}),
        "closed_trades": len(closed),
        "win_rate": round(len(wins) / len(closed), 4) if closed else None,
        "realized_pnl": round(realized, 2),
    }


def latest_prices(symbols: list[str]) -> dict:
    if not symbols:
        return {}
    import yfinance as yf

    out = {}
    for s in symbols:
        hist = yf.Ticker(s).history(period="5d")
        if not hist.empty:
            out[s] = float(hist["Close"].iloc[-1])
    return out


def spy_return(start: str, end: str) -> float | None:
    import yfinance as yf

    hist = yf.Ticker("SPY").history(start=start, end=end)
    if len(hist) < 2:
        return None
    return float(hist["Close"].iloc[-1] / hist["Open"].iloc[0] - 1)


def portfolio_stats(state: dict, use_prices: bool) -> dict:
    positions = state.get("positions", {})
    entries = state.get("entry_prices", {})
    prices, priced = {}, False
    if use_prices:
        try:
            prices = latest_prices(list(positions))
            priced = bool(prices) or not positions
        except Exception as e:  # no network etc.
            print(f"  ! price lookup failed ({e}); valuing positions at entry price")
    holdings = sum(sh * prices.get(s, entries.get(s, 0)) for s, sh in positions.items())
    total = float(state.get("capital", 0)) + holdings
    return {
        "started": str(state.get("started", ""))[:10],
        "cash": round(float(state.get("capital", 0)), 2),
        "open_positions": {s: int(sh) for s, sh in positions.items()},
        "total_value": round(total, 2),
        "return_pct": round((total - INITIAL) / INITIAL * 100, 2),
        "peak_value": round(float(state.get("peak_value", total)), 2),
        "valued_at": "latest market prices" if priced else "entry prices (no live prices)",
    }


def tick_stats(ticks: list[dt.datetime]) -> tuple[dict, dict]:
    if not ticks:
        return {"scheduled_runs": 0}, {}
    per_day = collections.Counter(t.date().isoformat() for t in ticks)
    days = sorted(per_day)
    gaps = [
        (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days
        for a, b in zip(days, days[1:])
    ]
    return {
        "scheduled_runs": len(ticks),
        "first_run": ticks[0].isoformat(timespec="minutes"),
        "last_run": ticks[-1].isoformat(timespec="minutes"),
        "days_with_runs": len(days),
        "longest_gap_days": max(gaps) if gaps else 0,
    }, dict(sorted(per_day.items()))


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--local", action="store_true", help="read local JSON files instead of AWS")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--trades-table", default=os.environ.get("TRADES_TABLE", "quant-trades"))
    ap.add_argument("--state-table", default=os.environ.get("STATE_TABLE", "quant-paper-state"))
    ap.add_argument("--log-group", default=os.environ.get("CW_LOG_GROUP", "/quant/paper-trader"))
    ap.add_argument("--no-prices", action="store_true", help="skip yfinance (offline)")
    ap.add_argument("--out", default="track_record")
    args = ap.parse_args()

    summary: dict = {"source": "local files" if args.local else f"AWS ({args.region})",
                     "generated": dt.datetime.now().isoformat(timespec="seconds")}
    trades, state, ticks_by_day = [], None, {}

    if args.local:
        trades, state = load_local()
    else:
        try:
            trades = load_trades_dynamo(args.trades_table, args.region)
        except Exception as e:
            summary["trades_error"] = f"{type(e).__name__}: {e}"
        try:
            state = load_state_dynamo(args.state_table, args.region)
        except Exception as e:
            summary["state_error"] = f"{type(e).__name__}: {e}"
        try:
            summary["uptime"], ticks_by_day = tick_stats(load_ticks(args.log_group, args.region))
        except Exception as e:
            summary["uptime_error"] = f"{type(e).__name__}: {e}"

    summary["trades"] = trade_stats(trades)
    if state:
        summary["portfolio"] = portfolio_stats(state, not args.no_prices)
        if not args.no_prices and summary["portfolio"]["started"]:
            try:
                r = spy_return(summary["portfolio"]["started"], dt.date.today().isoformat())
                if r is not None:
                    summary["benchmark_spy_return_pct"] = round(r * 100, 2)
            except Exception as e:
                summary["benchmark_error"] = f"{type(e).__name__}: {e}"

    # ── write files ──
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, default=str)
    if trades:
        rows = sorted(trades, key=_ts)
        fields = list(dict.fromkeys(k for t in rows for k in t))
        with open(os.path.join(args.out, "trades.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
    if ticks_by_day:
        with open(os.path.join(args.out, "ticks_by_day.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "runs"])
            w.writerows(ticks_by_day.items())

    # ── print ──
    t, p, u = summary["trades"], summary.get("portfolio"), summary.get("uptime")
    print(f"\nTrack record  ({summary['source']})\n" + "-" * 44)
    if u and u.get("scheduled_runs"):
        print(f"Scheduled runs : {u['scheduled_runs']} on {u['days_with_runs']} days "
              f"({u['first_run'][:10]} → {u['last_run'][:10]}, longest gap {u['longest_gap_days']}d)")
    if t["total_trades"]:
        wr = f"{t['win_rate']:.0%}" if t["win_rate"] is not None else "n/a"
        print(f"Trades         : {t['total_trades']} {t['by_action']} "
              f"({t['first_trade']} → {t['last_trade']}, {t['calendar_days_span']} days)")
        print(f"Symbols        : {len(t['symbols_traded'])}  ·  closed {t['closed_trades']}  ·  "
              f"win rate {wr}  ·  realized P&L ${t['realized_pnl']:,.2f}")
    else:
        print("Trades         : none found")
    if p:
        print(f"Portfolio      : ${p['total_value']:,.2f} ({p['return_pct']:+.2f}% since {p['started']}, "
              f"valued at {p['valued_at']})")
    if "benchmark_spy_return_pct" in summary:
        print(f"SPY same period: {summary['benchmark_spy_return_pct']:+.2f}%")
    for k in ("trades_error", "state_error", "uptime_error", "benchmark_error"):
        if k in summary:
            print(f"! {k.replace('_', ' ')}: {summary[k]}")
    print(f"\nWrote {args.out}/summary.json" + (", trades.csv" if trades else "")
          + (", ticks_by_day.csv" if ticks_by_day else ""))


if __name__ == "__main__":
    main()
