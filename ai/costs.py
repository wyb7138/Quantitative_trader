"""Token usage -> estimated USD cost, logged for every LLM call.

Prices are USD per million tokens (list prices, December 2026).  Update this
table if pricing changes; unknown models are logged with cost None.
"""

from ai.usage_log import log_event

PRICES_PER_MTOK = {
    # model id: (input, output)
    "claude-haiku-5-5": (0.10, 0.50),    # prompts up to 100K tokens
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


def estimate_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    p = PRICES_PER_MTOK.get(model)
    if not p:
        return None
    return round((input_tokens * p[0] + output_tokens * p[1]) / 1_000_000, 6)


def record_usage(msg, model: str, purpose: str) -> None:
    """Log tokens and estimated cost from an Anthropic Messages response."""
    try:
        u = msg.usage
        inp = int(getattr(u, "input_tokens", 0) or 0) + int(getattr(u, "cache_read_input_tokens", 0) or 0)
        out = int(getattr(u, "output_tokens", 0) or 0)
    except Exception:
        return
    log_event("llm_call", purpose=purpose, model=model, input_tokens=inp,
              output_tokens=out, est_usd=estimate_usd(model, inp, out))
