"""Generative-AI layer: plain-English strategy -> validated config, and
backtest results -> plain-English explanation.

Design rules
  * The LLM never produces numbers that are shown as results.  It only
    (1) chooses strategy parameters, which are clamped to safe ranges, and
    (2) explains metrics that the backtest engine already computed.
  * Without an API key the app still works: a keyword fallback parses the
    strategy and a template writes the explanation (``source`` = "fallback").

Configuration (environment variables)
  ANTHROPIC_API_KEY   API key (local dev)
  AI_SECRET_ID        optional Secrets Manager id holding the key
                      (e.g. "quant-trader/anthropic"), used when no env key
  AI_MODEL            model id, default "claude-haiku-5-5"
"""

from __future__ import annotations

import datetime
import json
import os
import re
from functools import lru_cache

from ai.costs import record_usage
from config import DATA, PORTFOLIO, STRATEGY, UNIVERSE

MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5")
MAX_PROMPT_CHARS = 600
MAX_SYMBOLS = 10
MIN_START = datetime.date(2015, 1, 1)

# Allowed ranges for every tunable parameter: (min, max, type)
STRATEGY_BOUNDS = {
    "rsi_period": (5, 30, int),
    "rsi_oversold": (10, 45, float),
    "rsi_overbought": (55, 90, float),
    "bb_period": (10, 50, int),
    "bb_std": (1.0, 3.5, float),
    "signal_threshold": (1, 3, int),
    "max_positions": (1, 10, int),
}
PORTFOLIO_BOUNDS = {
    "position_size": (0.02, 0.5, float),
    "stop_loss_pct": (0.01, 0.3, float),
}

SECTORS = {
    "tech": ["AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "AVGO"],
    "finance": ["JPM", "V", "MA", "BAC"],
    "health": ["JNJ", "UNH", "ABBV", "PFE"],
    "consumer": ["WMT", "PG", "HD", "COST"],
}

TICKER_RE = re.compile(r"^[A-Z]{1,5}(\.[A-Z])?$")


# ── API client ───────────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def _api_key() -> str | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key
    secret_id = os.environ.get("AI_SECRET_ID")
    if not secret_id:
        return None
    try:
        import boto3

        raw = boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]
        try:
            return json.loads(raw).get("ANTHROPIC_API_KEY")
        except (ValueError, AttributeError):
            return raw.strip()
    except Exception:
        return None


@lru_cache(maxsize=1)
def _client():
    key = _api_key()
    if not key:
        return None
    try:
        import anthropic
    except ImportError:
        return None
    return anthropic.Anthropic(api_key=key, timeout=30.0, max_retries=1)


def ai_available() -> bool:
    return _client() is not None


# Models that reject a forced tool_choice (e.g. ones that think before
# answering).  Filled in at runtime the first time a model refuses.
_NO_FORCED_TOOL: set[str] = set()


def call_tool(model: str, system: str, tool: dict, user_content: str,
              max_tokens: int, purpose: str) -> dict | None:
    """Ask the model to answer through ``tool`` and return the tool input.

    Forces the tool when the model allows it.  If the API rejects a forced
    tool_choice for this model, retries with tool_choice "auto" and an
    explicit instruction to call the tool.  Returns None if the model still
    answers without calling it.  Other API errors propagate to the caller.
    """
    client = _client()
    if client is None:
        return None

    def _send(forced: bool):
        sys_text = system if forced else (
            system + f"\n\nAlways respond by calling the {tool['name']} tool exactly once. Do not reply with plain text."
        )
        kwargs = dict(model=model, max_tokens=max_tokens, system=sys_text, tools=[tool],
                      messages=[{"role": "user", "content": user_content}])
        kwargs["tool_choice"] = {"type": "tool", "name": tool["name"]} if forced else {"type": "auto"}
        msg = client.messages.create(**kwargs)
        record_usage(msg, model, purpose)
        return msg

    if model in _NO_FORCED_TOOL:
        msg = _send(forced=False)
    else:
        try:
            msg = _send(forced=True)
        except Exception as exc:
            if "tool_choice" not in str(exc):
                raise
            _NO_FORCED_TOOL.add(model)
            msg = _send(forced=False)
    block = next((b for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    return dict(block.input) if block is not None else None


# ── 1. Plain English -> strategy plan ────────────────────────────────────────

PLAN_TOOL = {
    "name": "set_strategy",
    "description": "Translate the user's trading idea into parameters for the "
                   "existing RSI + Bollinger Band + MACD backtest engine.",
    "input_schema": {
        "type": "object",
        "properties": {
            "symbols": {
                "type": "array", "items": {"type": "string"},
                "description": f"US stock tickers, at most {MAX_SYMBOLS}. Empty = default 20-stock universe.",
            },
            "start": {"type": "string", "description": "YYYY-MM-DD, or empty for default"},
            "end": {"type": "string", "description": "YYYY-MM-DD, or empty for default"},
            "strategy": {
                "type": "object",
                "description": "Only parameters the user's idea implies; omit the rest.",
                "properties": {k: {"type": "number"} for k in STRATEGY_BOUNDS},
            },
            "portfolio": {
                "type": "object",
                "description": "position_size and stop_loss_pct are fractions (0.05 = 5%).",
                "properties": {k: {"type": "number"} for k in PORTFOLIO_BOUNDS},
            },
            "summary": {"type": "string", "description": "One sentence restating the strategy in plain English."},
            "assumptions": {
                "type": "array", "items": {"type": "string"},
                "description": "Choices you made that the user did not specify, and any part of the "
                               "request the engine cannot do (e.g. shorting, options, news).",
            },
        },
        "required": ["symbols", "summary", "assumptions"],
    },
}

PLAN_SYSTEM = f"""You configure a long-only daily-bar stock backtester for beginners.
The engine scores each stock every day from three signals (each -1, 0 or +1):
RSI below rsi_oversold (+1) / above rsi_overbought (-1); close below the lower
Bollinger Band (+1) / above the upper band (-1); MACD histogram positive (+1) /
negative (-1). It buys the highest-scoring stocks whose score >= signal_threshold,
holds at most max_positions, sells when a stock drops out, and exits any position
that falls stop_loss_pct below entry.

Current defaults: {json.dumps({**STRATEGY, **{k: PORTFOLIO[k] for k in PORTFOLIO_BOUNDS}})}
Default universe: {", ".join(UNIVERSE)}. Default period: {DATA["default_start"]} to {DATA["default_end"]}.
Sector shortcuts: {json.dumps(SECTORS)}.

Map the idea onto these parameters as faithfully as possible. "Conservative" usually
means tighter stops, smaller positions, higher threshold; "aggressive" the opposite.
Never invent performance numbers. If the idea needs something the engine cannot do
(shorting, options, crypto, news, fundamentals), say so in assumptions. Today is
{datetime.date.today()}."""


def _clamp(value, lo, hi, typ):
    try:
        v = typ(round(float(value))) if typ is int else float(value)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, v))


def _valid_date(s: str | None, fallback: str) -> str:
    try:
        d = datetime.date.fromisoformat((s or "").strip())
    except ValueError:
        return fallback
    d = max(MIN_START, min(d, datetime.date.today()))
    return d.isoformat()


def _trim(text: str, limit: int) -> str:
    """Shorten at a sentence or word boundary instead of mid-word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return cut[: end + 1] if end > limit // 2 else cut[: cut.rfind(" ")] + "…"


def validate_plan(raw: dict) -> dict:
    """Clamp every field to safe ranges.  Never trust model output directly."""
    notes = list(raw.get("assumptions") or [])[:6]

    symbols = []
    for s in raw.get("symbols") or []:
        s = str(s).strip().upper()
        if TICKER_RE.match(s) and s not in symbols:
            symbols.append(s)
    if len(symbols) > MAX_SYMBOLS:
        notes.append(f"Limited to the first {MAX_SYMBOLS} tickers.")
        symbols = symbols[:MAX_SYMBOLS]

    strategy = {}
    for k, v in (raw.get("strategy") or {}).items():
        if k in STRATEGY_BOUNDS:
            c = _clamp(v, *STRATEGY_BOUNDS[k])
            if c is not None:
                strategy[k] = c
    portfolio = {}
    for k, v in (raw.get("portfolio") or {}).items():
        if k in PORTFOLIO_BOUNDS:
            v = float(v) / 100 if isinstance(v, (int, float)) and v > 1 else v  # "5" -> 0.05
            c = _clamp(v, *PORTFOLIO_BOUNDS[k])
            if c is not None:
                portfolio[k] = c

    # Keep RSI thresholds ordered
    lo = strategy.get("rsi_oversold", STRATEGY["rsi_oversold"])
    hi = strategy.get("rsi_overbought", STRATEGY["rsi_overbought"])
    if lo >= hi:
        strategy.pop("rsi_oversold", None)
        strategy.pop("rsi_overbought", None)

    start = _valid_date(raw.get("start"), DATA["default_start"])
    end = _valid_date(raw.get("end"), DATA["default_end"])
    if (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days < 90:
        start, end = DATA["default_start"], DATA["default_end"]
        notes.append("Period was under 3 months, so the default period was used.")

    return {
        "symbols": symbols,
        "start": start,
        "end": end,
        "strategy": strategy,
        "portfolio": portfolio,
        "summary": str(raw.get("summary") or "").strip()[:300],
        "assumptions": [_trim(str(n), 400) for n in notes],
    }


def _fallback_plan(text: str) -> dict:
    """Keyword parser used when no API key is configured."""
    t = text.lower()
    symbols = [w for w in re.findall(r"\b[A-Z]{1,5}\b", text) if w in UNIVERSE]
    for sector, syms in SECTORS.items():
        if sector in t:
            symbols += [s for s in syms if s not in symbols]
    strategy, portfolio = {}, {}
    m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:stop|loss)|stop[^\d]{0,15}(\d+(?:\.\d+)?)\s*%", t)
    if m:
        portfolio["stop_loss_pct"] = float(m.group(1) or m.group(2)) / 100
    if "conservative" in t or "safe" in t:
        strategy["signal_threshold"] = 2
        portfolio.setdefault("stop_loss_pct", 0.03)
        portfolio["position_size"] = 0.10
    if "aggressive" in t:
        strategy["signal_threshold"] = 1
        strategy["max_positions"] = 8
        portfolio["position_size"] = 0.20
    if "oversold" in t:
        strategy["rsi_oversold"] = 35
    years = re.findall(r"\b(20[12]\d)\b", t)
    plan = {
        "symbols": symbols,
        "start": f"{min(years)}-01-01" if years else "",
        "end": f"{max(years)}-12-31" if len(years) > 1 else "",
        "strategy": strategy,
        "portfolio": portfolio,
        "summary": "Keyword-based reading of your idea (AI is not configured on this server).",
        "assumptions": ["Parsed with simple keyword rules; add an API key for full understanding."],
    }
    return validate_plan(plan)


def parse_strategy(text: str) -> tuple[dict, str]:
    """Return (validated plan, source) where source is "ai" or "fallback"."""
    text = (text or "").strip()[:MAX_PROMPT_CHARS]
    client = _client()
    if client is None:
        return _fallback_plan(text), "fallback"
    try:
        raw = call_tool(MODEL, PLAN_SYSTEM, PLAN_TOOL, text, 1500, "parse_strategy")
        if raw is None:
            raise ValueError("model did not call the tool")
        return validate_plan(raw), "ai"
    except Exception as exc:  # network, quota, malformed output
        plan = _fallback_plan(text)
        plan["assumptions"].append(f"AI request failed ({type(exc).__name__}); used keyword rules.")
        return plan, "fallback"


# ── 2. Backtest -> plain-English explanation ─────────────────────────────────

EXPLAIN_SYSTEM = """You explain stock-strategy backtest results to beginners in plain English.
Rules:
- Use ONLY the numbers provided. Do not invent or estimate any figure.
- 120-180 words in total; finish every part. Four short parts with these bold labels: **Verdict**, **Why**,
  **Risk**, **Try next**.
- Verdict: did it beat buy-and-hold, and was the ride smoother or bumpier?
- Why: point to concrete evidence (win rate, stop losses, which symbols made or lost money).
- Risk: one honest caveat (e.g. few trades, short period, past results do not predict
  future returns, costs).
- Try next: one specific parameter change the user could test.
- This is an educational simulation, not financial advice. Never tell the user to buy
  or sell a real security."""


def _trade_digest(trades: list[dict]) -> dict:
    closed = [t for t in trades if t.get("action") in ("SELL", "STOP_LOSS")]
    by_sym: dict[str, float] = {}
    for t in closed:
        by_sym[t["symbol"]] = by_sym.get(t["symbol"], 0.0) + float(t.get("pnl", 0))
    ranked = sorted(by_sym.items(), key=lambda kv: kv[1], reverse=True)
    return {
        "closed_trades": len(closed),
        "stop_losses": sum(1 for t in closed if t["action"] == "STOP_LOSS"),
        "best_symbols": [{"symbol": s, "pnl": round(p, 2)} for s, p in ranked[:3]],
        "worst_symbols": [{"symbol": s, "pnl": round(p, 2)} for s, p in ranked[-3:][::-1] if p < 0],
    }


def _fallback_explanation(metrics: dict, digest: dict) -> str:
    alpha = metrics.get("Alpha (approx)", "n/a")
    beat = alpha.startswith("+") if isinstance(alpha, str) else False
    best = ", ".join(s["symbol"] for s in digest["best_symbols"]) or "none"
    return (
        f"**Verdict** The strategy returned {metrics.get('Total Return', 'n/a')} versus "
        f"{metrics.get('Buy & Hold Return', 'n/a')} for buy-and-hold, so it "
        f"{'beat' if beat else 'trailed'} the benchmark. Max drawdown was {metrics.get('Max Drawdown', 'n/a')}.\n\n"
        f"**Why** {digest['closed_trades']} closed trades with a win rate of {metrics.get('Win Rate', 'n/a')}; "
        f"{digest['stop_losses']} hit the stop loss. Biggest contributors: {best}.\n\n"
        f"**Risk** This is a simulation on past data and does not predict future returns.\n\n"
        f"**Try next** Change one parameter (for example the stop loss) and compare."
    )


def explain_backtest(metrics: dict, trades: list[dict], context: dict | None = None) -> tuple[str, str]:
    """Return (markdown explanation, source)."""
    digest = _trade_digest(trades or [])
    client = _client()
    if client is None:
        return _fallback_explanation(metrics, digest), "fallback"
    payload = {"strategy": context or {}, "metrics": metrics, "trades": digest}
    try:
        msg = client.messages.create(
            model=MODEL,
            max_tokens=1500,
            system=EXPLAIN_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload, default=str)}],
        )
        record_usage(msg, MODEL, "explain_backtest")
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        if text and getattr(msg, "stop_reason", None) == "max_tokens":
            # Never show a half sentence: cut back to the last full sentence.
            cut = max(text.rfind(". "), text.rfind(".\n"), text.rfind(".**"))
            text = (text[: cut + 1] if cut > 0 else text) + "\n\n(Explanation shortened.)"
        return (text or _fallback_explanation(metrics, digest)), ("ai" if text else "fallback")
    except Exception:
        return _fallback_explanation(metrics, digest), "fallback"
