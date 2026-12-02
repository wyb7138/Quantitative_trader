"""Flask application factory and HTTP routes.

Routes
  GET  /                     dashboard (single-page UI)
  GET  /api/config           universe + strategy/portfolio defaults
  GET  /api/signals          current signal scores  (?symbols=AAPL,MSFT)
  POST /api/backtest         run a backtest         {symbols, start, end}
  GET  /api/trades           trade history + stats  (?symbol=&limit=)
  GET  /api/portfolio        paper-trading portfolio snapshot
  POST /api/paper/tick       run one paper-trading tick
  GET  /api/health           liveness probe
  GET  /api/ai/status        whether the LLM is configured
  POST /api/ai/strategy      plain-English idea -> backtest + explanation
  POST /api/ai/explain       explain an existing backtest result
  POST /api/ai/feedback      thumbs up/down + optional comment
  GET  /api/ai/usage         tester stats (requires ?token=ADMIN_TOKEN)

  Strategy agent (changes require the X-Admin-Token header = ADMIN_TOKEN;
  without ADMIN_TOKEN set they are allowed only from localhost):
  GET  /api/agent            goal, mode, active version, pending proposal, history
  POST /api/agent/goal       {text, risk, max_drawdown_pct}
  POST /api/agent/settings   {mode: "approve"|"auto", paused: bool}
  POST /api/agent/run        run the agent now
  POST /api/agent/decide     {proposal_id, approve: bool}
  POST /api/agent/rollback   {version}
"""

import os
import time
import traceback
from collections import defaultdict, deque

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from web import services


def _parse_symbols(raw) -> list[str] | None:
    """Accept a comma/space separated string or a list; normalise to upper."""
    if not raw:
        return None
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    syms = [s.strip().upper() for s in raw if s and s.strip()]
    return syms or None


# Simple per-client limit on LLM calls so a public demo URL cannot run up costs.
AI_CALLS_PER_HOUR = int(os.environ.get("AI_CALLS_PER_HOUR", "30"))
_ai_calls: dict[str, deque] = defaultdict(deque)


def _ai_rate_limited() -> bool:
    client = (request.headers.get("X-Forwarded-For") or request.remote_addr or "?").split(",")[0]
    now = time.time()
    q = _ai_calls[client]
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= AI_CALLS_PER_HOUR:
        return True
    q.append(now)
    return False


def _is_admin() -> bool:
    token = os.environ.get("ADMIN_TOKEN")
    if token:
        return request.headers.get("X-Admin-Token") == token
    # No token configured: allow only direct local requests (development).
    return not request.headers.get("X-Forwarded-For") and request.remote_addr in ("127.0.0.1", "::1")


def create_app() -> Flask:
    app = Flask(__name__)

    # ── pages ────────────────────────────────────────────────────────────
    @app.route("/")
    def index():
        return render_template("index.html")

    # ── api ──────────────────────────────────────────────────────────────
    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok"})

    @app.get("/api/config")
    def config():
        return jsonify(services.get_config())

    @app.get("/api/signals")
    def signals():
        symbols = _parse_symbols(request.args.get("symbols"))
        return jsonify(services.get_signals(symbols))

    @app.post("/api/backtest")
    def backtest():
        payload = request.get_json(silent=True) or {}
        symbols = _parse_symbols(payload.get("symbols"))
        start = (payload.get("start") or "").strip() or None
        end = (payload.get("end") or "").strip() or None
        result = services.run_backtest_service(symbols, start, end)
        status = 400 if "error" in result else 200
        return jsonify(result), status

    @app.get("/api/trades")
    def trades():
        symbol = request.args.get("symbol") or None
        try:
            limit = int(request.args.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        return jsonify(services.get_trades(symbol, limit))

    @app.get("/api/portfolio")
    def portfolio():
        return jsonify(services.get_portfolio())

    @app.post("/api/paper/tick")
    def paper_tick():
        return jsonify(services.run_paper_tick())

    # ── ai ───────────────────────────────────────────────────────────────
    @app.get("/api/ai/status")
    def ai_status():
        return jsonify(services.ai_status())

    @app.post("/api/ai/strategy")
    def ai_strategy():
        if _ai_rate_limited():
            return jsonify({"error": "Rate limit reached. Try again in an hour."}), 429
        payload = request.get_json(silent=True) or {}
        result = services.ai_strategy_service(payload.get("prompt", ""))
        return jsonify(result), (400 if "error" in result else 200)

    @app.post("/api/ai/explain")
    def ai_explain():
        if _ai_rate_limited():
            return jsonify({"error": "Rate limit reached. Try again in an hour."}), 429
        payload = request.get_json(silent=True) or {}
        result = services.ai_explain_service(
            payload.get("metrics") or {}, payload.get("trades") or [], payload.get("context")
        )
        return jsonify(result), (400 if "error" in result else 200)

    @app.post("/api/ai/feedback")
    def ai_feedback():
        payload = request.get_json(silent=True) or {}
        return jsonify(services.ai_feedback_service(
            payload.get("run_id", ""), payload.get("helpful"), payload.get("comment", "")
        ))

    @app.get("/api/ai/usage")
    def ai_usage():
        token = os.environ.get("ADMIN_TOKEN")
        if not token or request.args.get("token") != token:
            return jsonify({"error": "Not authorized."}), 403
        return jsonify(services.ai_usage())

    # ── strategy agent ───────────────────────────────────────────────────
    from agent import agent as strategy_agent

    def _admin_call(fn):
        if not _is_admin():
            return jsonify({"error": "Admin token required to change the strategy."}), 403
        try:
            return jsonify(fn())
        except strategy_agent.AgentError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.get("/api/agent")
    def agent_state():
        state = strategy_agent.public_state()
        state["can_edit"] = _is_admin() or bool(os.environ.get("ADMIN_TOKEN"))
        return jsonify(state)

    @app.post("/api/agent/goal")
    def agent_goal():
        payload = request.get_json(silent=True) or {}
        return _admin_call(lambda: (strategy_agent.set_goal(payload), strategy_agent.public_state())[1])

    @app.post("/api/agent/settings")
    def agent_settings():
        p = request.get_json(silent=True) or {}
        return _admin_call(lambda: (strategy_agent.set_mode(p.get("mode"), p.get("paused")),
                                    strategy_agent.public_state())[1])

    @app.post("/api/agent/run")
    def agent_run():
        if _ai_rate_limited():
            return jsonify({"error": "Rate limit reached. Try again in an hour."}), 429
        return _admin_call(lambda: {"proposal": strategy_agent.run_agent("manual"),
                                    "state": strategy_agent.public_state()})

    @app.post("/api/agent/decide")
    def agent_decide():
        p = request.get_json(silent=True) or {}
        return _admin_call(lambda: (strategy_agent.decide(str(p.get("proposal_id", "")), bool(p.get("approve"))),
                                    strategy_agent.public_state())[1])

    @app.post("/api/agent/rollback")
    def agent_rollback():
        p = request.get_json(silent=True) or {}
        try:
            version = int(p.get("version"))
        except (TypeError, ValueError):
            return jsonify({"error": "version must be a number"}), 400
        return _admin_call(lambda: (strategy_agent.rollback(version), strategy_agent.public_state())[1])

    # ── favicon ──────────────────────────────────────────────────────────
    @app.get("/favicon.ico")
    def favicon():
        return "", 204

    # ── errors ───────────────────────────────────────────────────────────
    @app.errorhandler(Exception)
    def handle_error(exc):
        if isinstance(exc, HTTPException):
            return jsonify({"error": exc.description}), exc.code
        app.logger.error("Unhandled error: %s\n%s", exc, traceback.format_exc())
        return jsonify({"error": str(exc)}), 500

    return app
