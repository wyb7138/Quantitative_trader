"""Collect recent headlines for the trading universe.

Provider: Yahoo Finance via ``yfinance`` (free, no key).  The function returns
plain dicts so another provider (Finnhub, Alpaca News, NewsAPI) can be added
behind ``collect_news`` without touching the agent.

yfinance has returned two shapes for ``Ticker.news`` over time:
  old: {"title", "publisher", "link", "providerPublishTime"}
  new: {"content": {"title", "summary", "pubDate", "provider": {...}, "canonicalUrl": {...}}}
Both are handled.
"""

from __future__ import annotations

import datetime as dt

MARKET_PROXY = "SPY"


def _parse_item(raw: dict, symbol: str) -> dict | None:
    c = raw.get("content") if isinstance(raw.get("content"), dict) else None
    if c:
        title = c.get("title")
        summary = c.get("summary") or c.get("description") or ""
        publisher = (c.get("provider") or {}).get("displayName", "")
        url = (c.get("canonicalUrl") or c.get("clickThroughUrl") or {}).get("url", "")
        when = c.get("pubDate") or c.get("displayTime")
        try:
            ts = dt.datetime.fromisoformat(str(when).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            ts = None
    else:
        title = raw.get("title")
        summary = raw.get("summary", "")
        publisher = raw.get("publisher", "")
        url = raw.get("link", "")
        epoch = raw.get("providerPublishTime")
        ts = dt.datetime.fromtimestamp(epoch, dt.timezone.utc) if epoch else None
    if not title:
        return None
    return {
        "symbol": symbol,
        "title": str(title).strip()[:200],
        "summary": str(summary).strip()[:280],
        "publisher": publisher,
        "url": url,
        "published": ts.isoformat(timespec="minutes") if ts else None,
        "_ts": ts,
    }


def collect_news(symbols: list[str], days: int = 7, per_symbol: int = 4) -> dict:
    """Return {"items": [...], "errors": [...], "fetched_at": iso}.

    Keeps at most ``per_symbol`` headlines per ticker from the last ``days``
    days, plus market-wide headlines (SPY), de-duplicated by title.
    """
    import yfinance as yf

    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    seen, items, errors = set(), [], []
    for sym in [MARKET_PROXY] + list(symbols):
        try:
            raw_items = yf.Ticker(sym).news or []
        except Exception as exc:
            errors.append(f"{sym}: {type(exc).__name__}")
            continue
        kept = 0
        for raw in raw_items:
            item = _parse_item(raw, "MARKET" if sym == MARKET_PROXY else sym)
            if not item or item["title"].lower() in seen:
                continue
            if item["_ts"] and item["_ts"] < cutoff:
                continue
            seen.add(item["title"].lower())
            item.pop("_ts")
            items.append(item)
            kept += 1
            if kept >= per_symbol:
                break
    return {
        "items": items,
        "errors": errors,
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }


def news_for_prompt(news: dict, max_items: int = 80) -> str:
    """Compact text block for the LLM: one line per headline."""
    lines = []
    for n in news["items"][:max_items]:
        date = (n["published"] or "")[:10]
        summary = f" — {n['summary'][:160]}" if n["summary"] else ""
        lines.append(f"[{n['symbol']}] {date} {n['title']}{summary}")
    return "\n".join(lines) or "(no headlines found)"
