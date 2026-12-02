"""News-aware strategy agent.

One run (scheduled weekly, or "Run agent now" in the UI):

  1. Load the user's goal and the active strategy version.
  2. Backtest the active strategy on the last ~12 months (baseline).
  3. Collect recent headlines for the universe + the market.
  4. Ask Claude for a proposal: parameter changes and temporary exclusions,
     each with a reason, tied to the goal.
  5. Guardrails: clamp to safe ranges, limit how far any setting can move in
     one run, cap exclusions, universe-only tickers.
  6. Validate: backtest the proposal on the same window.  It must not break
     the goal's drawdown limit or score worse on the goal's objective.
  7. Mode "approve" (default): store as pending for the user.
     Mode "auto": apply immediately as a new version (only if validation passed).

The LLM proposes; deterministic code decides.  Every version is stored with
its reason so any change can be audited and rolled back.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid

import numpy as np

from agent import news as news_mod
from agent import store
from ai import assistant
from ai.usage_log import log_event
from backtest.engine import run_backtest
from config import PORTFOLIO, STRATEGY, UNIVERSE
from data.fetcher import fetch
from strategy.overrides import config_overrides
from strategy.signals import compute_signals

AGENT_MODEL = os.environ.get("AGENT_MODEL", "claude-sonnet-5-5")
VALIDATION_DAYS = int(os.environ.get("AGENT_VALIDATION_DAYS", "365"))
MAX_EXCLUDED = 4
RISK_PROFILES = ("conservative", "moderate", "aggressive")

# Largest change allowed per run for each parameter.
STEP_LIMITS = {
    "rsi_period": 3, "rsi_oversold": 5, "rsi_overbought": 5,
    "bb_period": 5, "bb_std": 0.5, "signal_threshold": 1, "max_positions": 2,
    "position_size": 0.05, "stop_loss_pct": 0.02,
}

# Objective per risk profile and how much worse a candidate may score.
OBJECTIVES = {
    "conservative": ("calmar", 0.10),
    "moderate": ("sharpe", 0.10),
    "aggressive": ("total_return_pct", 1.0),
}


class AgentError(Exception):
    pass


# ── goal ─────────────────────────────────────────────────────────────────────

def normalize_goal(raw: dict) -> dict:
    text = str(raw.get("text") or "").strip()[:500]
    if len(text) < 5:
        raise AgentError("Describe your goal in a sentence.")
    risk = str(raw.get("risk") or "moderate").lower()
    if risk not in RISK_PROFILES:
        risk = "moderate"
    try:
        dd = float(raw.get("max_drawdown_pct") or {"conservative": 8, "moderate": 15, "aggressive": 30}[risk])
    except (TypeError, ValueError):
        dd = 15.0
    return {"text": text, "risk": risk, "max_drawdown_pct": max(2.0, min(60.0, dd)),
            "updated_at": store.now_iso()}


# ── backtest scoring ─────────────────────────────────────────────────────────

def _score(pv, trades) -> dict:
    v = pv["value"].astype(float)
    r = v.pct_change().dropna()
    initial = float(PORTFOLIO["initial_capital"])
    total = (v.iloc[-1] / initial - 1) * 100
    dd = float(((v - v.cummax()) / v.cummax()).min() * 100)
    sharpe = float(r.mean() / r.std() * np.sqrt(252)) if r.std() > 1e-10 else 0.0
    years = max(len(v) / 252, 1e-9)
    cagr = (v.iloc[-1] / initial) ** (1 / years) - 1
    calmar = float(cagr / abs(dd / 100)) if dd < -1e-6 else float(cagr * 100)
    closed = trades[trades["action"].isin(["SELL", "STOP_LOSS"])] if len(trades) else trades
    return {
        "total_return_pct": round(float(total), 2),
        "max_drawdown_pct": round(dd, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "closed_trades": int(len(closed)),
    }


def _window(end: str | None = None) -> tuple[str, str]:
    end_d = dt.date.fromisoformat(end) if end else dt.date.today()
    return (end_d - dt.timedelta(days=VALIDATION_DAYS)).isoformat(), end_d.isoformat()


def _load_prices(symbols: list[str], start: str, end: str) -> dict:
    data = fetch(symbols, start=start, end=end)
    return {k: v for k, v in data.items() if not v.empty and len(v) > 60}


def backtest_overrides(prices: dict, strategy: dict, portfolio: dict, excluded: list[str]) -> dict:
    usable = {k: v for k, v in prices.items() if k not in excluded}
    if len(usable) < 2:
        raise AgentError("Not enough price data to validate.")
    with config_overrides(strategy, portfolio):
        sig = {s: compute_signals(df) for s, df in usable.items()}
        pv, trades = run_backtest(usable, sig)
    return _score(pv, trades)


def _market_snapshot(prices: dict, strategy: dict) -> list[dict]:
    rows = []
    with config_overrides(strategy, {}):
        for sym, df in prices.items():
            s = compute_signals(df).iloc[-1]
            close = df["Close"].astype(float)
            m1 = (close.iloc[-1] / close.iloc[-22] - 1) * 100 if len(close) > 22 else None
            rows.append({"symbol": sym, "score": int(s["score"]), "rsi": round(float(s["rsi"]), 1),
                         "return_1m_pct": round(float(m1), 1) if m1 is not None else None})
    return sorted(rows, key=lambda r: r["score"], reverse=True)


# ── LLM proposal ─────────────────────────────────────────────────────────────

PROPOSAL_TOOL = {
    "name": "propose_strategy_update",
    "description": "Propose (or decline) changes to the trading strategy for the coming week.",
    "input_schema": {
        "type": "object",
        "properties": {
            "market_summary": {"type": "string", "description": "2-3 sentences on what the news says about the market and these stocks."},
            "symbol_notes": {
                "type": "array",
                "description": "Only stocks with notable news.",
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "sentiment": {"type": "integer", "description": "-2 very negative … +2 very positive"},
                        "note": {"type": "string", "description": "One sentence, citing the headline."},
                    },
                    "required": ["symbol", "sentiment", "note"],
                },
            },
            "no_change": {"type": "boolean", "description": "True if the current strategy should stay as is."},
            "strategy": {"type": "object", "properties": {k: {"type": "number"} for k in assistant.STRATEGY_BOUNDS},
                         "description": "New values only for parameters you want to change."},
            "portfolio": {"type": "object", "properties": {k: {"type": "number"} for k in assistant.PORTFOLIO_BOUNDS},
                          "description": "Fractions, e.g. 0.04 = 4%."},
            "excluded": {"type": "array", "items": {"type": "string"},
                         "description": f"Complete list of tickers to sit out this week (max {MAX_EXCLUDED}); [] to clear."},
            "rationale": {"type": "string", "description": "Why these changes serve the user's goal, in plain English, 3-5 sentences."},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        },
        "required": ["market_summary", "no_change", "rationale", "confidence"],
    },
}


def _system_prompt() -> str:
    return f"""You are a cautious risk manager for a personal, rules-based stock trading system.
You do not pick stocks or predict prices. Each week you may adjust the system's
parameters so it better fits the user's goal given current news and conditions.

The engine is long-only on daily bars. Every day each stock gets a score from -3 to +3
(RSI oversold/overbought, Bollinger Band breaks, MACD direction). It buys the highest
scores >= signal_threshold, holds at most max_positions, each sized position_size of the
portfolio, and exits a position that falls stop_loss_pct below entry.

Parameter bounds: {json.dumps({**assistant.STRATEGY_BOUNDS, **assistant.PORTFOLIO_BOUNDS}, default=lambda t: t.__name__)}
Maximum change per week: {json.dumps(STEP_LIMITS)}. Larger moves will be cut down.

Rules:
- Default to no_change. Headlines are noisy and short-term; change only when the news or the
  backtest clearly conflicts with the user's goal.
- Defensive moves (tighter stop, smaller positions, higher threshold, fewer positions) fit
  elevated risk or a breached drawdown limit. Loosen only with a clear reason.
- Exclude a stock only for material company-specific negative news (fraud, guidance cut,
  major lawsuit, regulatory action), never for price moves alone. Max {MAX_EXCLUDED}.
- Use only the headlines and numbers provided. Do not invent events or figures.
- If part of the user's goal is something this engine cannot do (for example splitting
  money into separate pools with different rules, bonds, options, or crypto), say so
  plainly in the rationale and explain what you did instead.
- Write for a non-expert. This is not financial advice."""


def _ask_claude(context: dict) -> dict:
    if not assistant.ai_available():
        raise AgentError("The agent needs an Anthropic API key (ANTHROPIC_API_KEY or AI_SECRET_ID).")
    try:
        raw = assistant.call_tool(AGENT_MODEL, _system_prompt(), PROPOSAL_TOOL,
                                  context["prompt"], 4000, "agent_proposal")
    except Exception as exc:  # API error: show it in the UI instead of a 500
        raise AgentError(f"Claude request failed ({type(exc).__name__}): {str(exc)[:300]}") from exc
    if raw is None:
        raise AgentError("Claude answered without a proposal. Try running the agent again.")
    return raw


# Tests replace this to run the pipeline without network access.
PROPOSER = _ask_claude


# ── guardrails ───────────────────────────────────────────────────────────────

def apply_guardrails(raw: dict, active: dict) -> tuple[dict, dict, list[str], list[str]]:
    """Return (strategy overrides, portfolio overrides, excluded, notes)."""
    notes = []
    eff_s = {**STRATEGY, **active.get("strategy", {})}
    eff_p = {**PORTFOLIO, **active.get("portfolio", {})}
    plan = assistant.validate_plan({
        "symbols": [], "summary": "", "assumptions": [],
        "strategy": raw.get("strategy") or {}, "portfolio": raw.get("portfolio") or {},
    })
    new_s, new_p = dict(active.get("strategy", {})), dict(active.get("portfolio", {}))
    for target, effective, proposed in ((new_s, eff_s, plan["strategy"]), (new_p, eff_p, plan["portfolio"])):
        for k, v in proposed.items():
            cur = effective.get(k)
            step = STEP_LIMITS.get(k)
            if cur is not None and step is not None and abs(v - cur) > step + 1e-9:
                capped = cur + step if v > cur else cur - step
                capped = int(round(capped)) if isinstance(cur, int) and not isinstance(cur, bool) else round(capped, 4)
                notes.append(f"{k}: proposed {v} limited to {capped} (max weekly step {step}).")
                v = capped
            if cur is None or abs(float(v) - float(cur)) > 1e-9:
                target[k] = v
    excluded = []
    for sym in raw.get("excluded") or []:
        sym = str(sym).upper().strip()
        if sym in UNIVERSE and sym not in excluded:
            excluded.append(sym)
    if len(excluded) > MAX_EXCLUDED:
        notes.append(f"Exclusions capped at {MAX_EXCLUDED}.")
        excluded = excluded[:MAX_EXCLUDED]
    return new_s, new_p, excluded, notes


def _diff(active: dict, cand_s: dict, cand_p: dict) -> dict:
    out = {}
    for group, base, a_over, c_over in (("strategy", STRATEGY, active.get("strategy", {}), cand_s),
                                        ("portfolio", PORTFOLIO, active.get("portfolio", {}), cand_p)):
        for k in sorted(set(a_over) | set(c_over)):
            before, after = a_over.get(k, base.get(k)), c_over.get(k, base.get(k))
            if before != after:
                out[k] = {"from": before, "to": after}
    return out


def validate(goal: dict, active_m: dict, cand_m: dict) -> tuple[bool, list[str]]:
    """Decide whether a candidate may replace the active strategy.

    1. The drawdown limit comes first.  If the current strategy already breaks
       it, a candidate that cuts the worst drop by at least 1 point passes on
       that basis alone (fixing the breach outranks the objective).
    2. Otherwise the candidate must not break the limit (unless it is no worse
       than the current strategy) and must not score worse on the goal's
       objective beyond a small tolerance.
    """
    limit = -abs(goal["max_drawdown_pct"])
    a_dd, c_dd = active_m["max_drawdown_pct"], cand_m["max_drawdown_pct"]
    key, tol = OBJECTIVES[goal["risk"]]

    if a_dd < limit and c_dd >= a_dd + 1.0:
        status = "now within" if c_dd >= limit else "still over, but closer to"
        return True, [f"Passes: the current strategy breaks your {goal['max_drawdown_pct']}% drop limit "
                      f"(worst drop {a_dd}%); the proposal cuts it to {c_dd}%, {status} the limit. "
                      f"{key}: {active_m[key]} → {cand_m[key]}."]

    reasons, ok = [], True
    if c_dd < limit and c_dd < a_dd - 0.5:
        ok = False
        reasons.append(f"Worst drop {c_dd}% breaks your {goal['max_drawdown_pct']}% limit "
                       f"and is worse than the current {a_dd}%.")
    if cand_m[key] < active_m[key] - tol:
        ok = False
        reasons.append(f"{key} would fall from {active_m[key]} to {cand_m[key]} (your goal is {goal['risk']}).")
    if ok:
        dd_note = (f"worst drop {c_dd}% is within your {goal['max_drawdown_pct']}% limit" if c_dd >= limit
                   else f"worst drop {c_dd}% is over your {goal['max_drawdown_pct']}% limit but no worse than now ({a_dd}%)")
        reasons.append(f"Passes: {dd_note}; {key} {active_m[key]} → {cand_m[key]}.")
    return ok, reasons


def activity_warnings(active_m: dict, cand_m: dict) -> list[str]:
    """Flag proposals that look safe mainly because they stop trading.

    Informational only: it does not block the proposal, so the user can
    decide whether sitting mostly in cash matches the goal.
    """
    a, c = active_m.get("closed_trades", 0), cand_m.get("closed_trades", 0)
    if a >= 20 and c < a * 0.25:
        return [f"Note: the proposal trades far less ({c} vs {a} closed trades in the backtest window), "
                f"so much of its lower risk comes from holding cash rather than better trades."]
    return []


# ── main entry points ────────────────────────────────────────────────────────

def run_agent(trigger: str = "manual", end: str | None = None) -> dict:
    """Run one agent cycle and return the proposal record."""
    doc = store.load()
    goal = doc.get("goal")
    if not goal:
        raise AgentError("Set your goal first.")
    active = doc["active"]
    start, end = _window(end)

    prices = _load_prices(list(UNIVERSE), start, end)
    if len(prices) < 2:
        raise AgentError("Could not load price data for validation.")
    active_m = backtest_overrides(prices, active["strategy"], active["portfolio"], active["excluded"])
    snapshot = _market_snapshot(prices, active["strategy"])
    news = news_mod.collect_news(list(UNIVERSE))

    eff = {**STRATEGY, **active["strategy"], **{k: {**PORTFOLIO, **active["portfolio"]}[k]
                                                 for k in assistant.PORTFOLIO_BOUNDS}}
    prompt = (
        f"USER GOAL: {goal['text']}\nRisk profile: {goal['risk']}. Max acceptable drawdown: "
        f"{goal['max_drawdown_pct']}%.\n\n"
        f"CURRENT STRATEGY (v{active['version']}): {json.dumps(eff)}\n"
        f"Currently excluded: {active['excluded'] or 'none'}\n\n"
        f"BACKTEST OF CURRENT STRATEGY, {start} to {end}: {json.dumps(active_m)}\n\n"
        f"LATEST SIGNALS (score, RSI, 1-month return): {json.dumps(snapshot)}\n\n"
        f"HEADLINES FROM THE LAST 7 DAYS ({len(news['items'])}):\n{news_mod.news_for_prompt(news)}"
    )
    raw = PROPOSER({"prompt": prompt})

    proposal = {
        "id": uuid.uuid4().hex[:10],
        "created_at": store.now_iso(),
        "trigger": trigger,
        "model": AGENT_MODEL,
        "market_summary": str(raw.get("market_summary", ""))[:800],
        "symbol_notes": [n for n in (raw.get("symbol_notes") or []) if isinstance(n, dict)][:20],
        "rationale": str(raw.get("rationale", ""))[:1500],
        "confidence": raw.get("confidence", "low"),
        "news_count": len(news["items"]),
        "news_errors": news["errors"][:10],
        "news_sample": [{k: n[k] for k in ("symbol", "title", "publisher", "url", "published")}
                        for n in news["items"][:25]],
        "base_version": active["version"],
        "window": {"start": start, "end": end},
        "validation": {"active": active_m},
    }

    if raw.get("no_change"):
        proposal.update(status="no_change", changes={}, candidate=None, guardrail_notes=[])
    else:
        cand_s, cand_p, excluded, notes = apply_guardrails(raw, active)
        changes = _diff(active, cand_s, cand_p)
        excl_changed = sorted(excluded) != sorted(active["excluded"])
        proposal.update(changes=changes, guardrail_notes=notes,
                        excluded_from=active["excluded"], excluded_to=excluded,
                        candidate={"strategy": cand_s, "portfolio": cand_p, "excluded": excluded})
        if not changes and not excl_changed:
            proposal["status"] = "no_change"
        else:
            cand_m = backtest_overrides(prices, cand_s, cand_p, excluded)
            passed, reasons = validate(goal, active_m, cand_m)
            reasons += activity_warnings(active_m, cand_m)
            proposal["validation"].update(candidate=cand_m, passed=passed, reasons=reasons)
            if not passed:
                proposal["status"] = "blocked"
            elif doc["mode"] == "auto":
                store.apply_version(doc, cand_s, cand_p, excluded, "agent (auto)",
                                    assistant._trim(proposal["rationale"], 600), proposal["id"])
                proposal["status"] = "applied_auto"
            else:
                proposal["status"] = "pending"

    if doc.get("pending") and doc["pending"].get("status") == "pending":
        doc["pending"]["status"] = "superseded"
        doc["runs"].insert(0, _run_summary(doc["pending"]))
    doc["pending"] = proposal if proposal["status"] in ("pending", "blocked") else None
    doc["runs"].insert(0, _run_summary(proposal))
    store.save(doc)
    log_event("agent_run", trigger=trigger, status=proposal["status"], proposal_id=proposal["id"],
              changes=list(proposal.get("changes", {})), news_count=proposal["news_count"])
    return proposal


def _run_summary(p: dict) -> dict:
    return {"id": p["id"], "created_at": p["created_at"], "trigger": p.get("trigger"),
            "status": p["status"], "confidence": p.get("confidence"),
            "changes": p.get("changes", {}), "excluded_to": p.get("excluded_to"),
            "summary": assistant._trim(p.get("market_summary", ""), 400)}


def decide(proposal_id: str, approve: bool) -> dict:
    doc = store.load()
    p = doc.get("pending")
    if not p or p["id"] != proposal_id:
        raise AgentError("That proposal is no longer pending.")
    if p["status"] != "pending":
        raise AgentError("Blocked proposals can't be approved; they failed validation.")
    if p["base_version"] != doc["active"]["version"]:
        raise AgentError("The strategy changed since this proposal was made. Run the agent again.")
    if approve:
        c = p["candidate"]
        store.apply_version(doc, c["strategy"], c["portfolio"], c["excluded"], "you (approved)",
                            assistant._trim(p["rationale"], 600), p["id"])
    p["status"] = "approved" if approve else "rejected"
    p["decided_at"] = store.now_iso()
    doc["runs"] = [_run_summary(p) if r["id"] == p["id"] else r for r in doc["runs"]]
    doc["pending"] = None
    store.save(doc)
    log_event("agent_decision", proposal_id=proposal_id, approved=approve)
    return doc


def rollback(version: int) -> dict:
    doc = store.load()
    target = next((h for h in doc["history"] if h.get("version") == version), None)
    if target is None:
        raise AgentError(f"Version {version} not found.")
    store.apply_version(doc, dict(target["strategy"]), dict(target["portfolio"]),
                        list(target["excluded"]), "you (rollback)", f"Rolled back to v{version}")
    doc["pending"] = None
    store.save(doc)
    log_event("agent_rollback", to_version=version)
    return doc


def set_goal(raw: dict) -> dict:
    doc = store.load()
    doc["goal"] = normalize_goal(raw)
    store.save(doc)
    return doc


def set_mode(mode: str | None = None, paused: bool | None = None) -> dict:
    doc = store.load()
    if mode is not None:
        if mode not in ("approve", "auto"):
            raise AgentError("Mode must be 'approve' or 'auto'.")
        doc["mode"] = mode
    if paused is not None:
        doc["paused"] = bool(paused)
    store.save(doc)
    log_event("agent_settings", mode=doc["mode"], paused=doc["paused"])
    return doc


def public_state() -> dict:
    doc = store.load()
    a = doc["active"]
    return {
        **doc,
        "effective": {
            "strategy": {**STRATEGY, **a["strategy"]},
            "portfolio": {k: {**PORTFOLIO, **a["portfolio"]}[k] for k in assistant.PORTFOLIO_BOUNDS},
        },
        "agent_model": AGENT_MODEL,
        "ai_enabled": assistant.ai_available(),
        "broker": _broker_info(),
    }


def _broker_info() -> dict:
    name = os.environ.get("BROKER", "internal").lower()
    live = (name == "alpaca" and os.environ.get("ALPACA_LIVE", "").lower() == "true"
            and os.environ.get("ALLOW_LIVE_TRADING") == "I_UNDERSTAND_REAL_MONEY_IS_AT_RISK")
    return {"name": name, "live": live}
