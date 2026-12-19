"""Validate equity execution prices independently of cache/receipt clocks."""

from math import isfinite
import os

import pandas as pd

from app.data_sources.quote_time import observation_time
from app.observability.market import report
from app.services.market_schedule import CALENDAR_BY_MARKET, equity_order_session_error


DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES = 16
# Provider/exchange timestamps can lead the local clock by a small amount.
# Allow a short future window instead of rejecting genuinely fresh quotes.
QUOTE_CLOCK_SKEW_TOLERANCE_SECONDS = 2.0
# Tolerate tiny cross-fetch price drift (one tick) when comparing the snapshot
# price with the quote payload that arrived in the same cycle.
QUOTE_PRICE_MATCH_REL_TOLERANCE = 0.001
QUOTE_PRICE_MATCH_ABS_TOLERANCE = 0.01


def _quote_within_fresh_window(current_ts: float, observed: float, max_age: float) -> bool:
    age = current_ts - observed
    return -QUOTE_CLOCK_SKEW_TOLERANCE_SECONDS <= age <= max_age


def _quote_price_matches(price: float, quoted_price: float) -> bool:
    if quoted_price <= 0:
        return False
    tolerance = max(
        QUOTE_PRICE_MATCH_ABS_TOLERANCE,
        abs(float(price)) * QUOTE_PRICE_MATCH_REL_TOLERANCE,
    )
    return abs(float(price) - float(quoted_price)) <= tolerance


def parse_equity_quote_max_age_minutes(value):
    """Validate the shared settings and worker configuration contract."""
    minutes = float(value)
    if not isfinite(minutes) or not minutes.is_integer() or not 1 <= minutes <= 60:
        raise ValueError("settings.invalidEquityQuoteMaxAge")
    return int(minutes)


def equity_quote_max_age_seconds():
    try:
        minutes = parse_equity_quote_max_age_minutes(
            os.getenv("EQUITY_QUOTE_MAX_AGE_MINUTES", str(DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES))
        )
    except (ValueError, TypeError):
        minutes = DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES
    return minutes * 60.0


def execution_price_age_limit(key, fallback, execution_mode="live"):
    """Keep receipt expiry from overriding the configured equity quote window."""
    if execution_mode == "live" and str(key).split(":", 1)[0] in CALENDAR_BY_MARKET:
        return equity_quote_max_age_seconds()
    return fallback


def daily_signal_wait_reason(candidates, prices, seen_at, *, clock, max_age, quotes, now, execution_mode="live", skip_unavailable=False):
    """Describe the exact missing execution quotes without weakening freshness."""
    missing = sorted(str(member["key"]) for member in candidates if (
        str(member["key"]) not in prices
        or clock - seen_at.get(str(member["key"]), 0.0)
        > execution_price_age_limit(member["key"], max_age, execution_mode)
    ))
    if not missing:
        return ""
    details = []
    for key in missing[:10]:
        quote = quotes.get(key) or {}
        observed = observation_time(quote)
        age = f"{max(0, int(pd.Timestamp(now).timestamp() - observed))}s" if observed else "unknown"
        details.append(f"{key}[source={quote.get('quote_source') or quote.get('source') or 'unknown'},age={age}]")
    action = "skipping unavailable quotes" if skip_unavailable and len(missing) < len(candidates) else "waiting for fresh quotes"
    return f"Daily signal {action}: {len(missing)}/{len(candidates)}; " + ", ".join(details)


def filter_execution_prices(prices, equity_quotes, *, now, execution_mode):
    if execution_mode != "live":
        return prices
    current = pd.Timestamp(now)
    current_ts = current.timestamp()
    max_age = equity_quote_max_age_seconds()
    accepted = {}
    for key, price in prices.items():
        market = str(key).split(":", 1)[0]
        if market not in CALENDAR_BY_MARKET:
            accepted[key] = price
            continue
        quote = equity_quotes.get(key) or {}
        if quote.get("stale"):
            report(quote.get("quote_source") or market, "execution_check", "stale")
            continue
        observed = observation_time(quote)
        try:
            quoted_price = float(quote.get("last") or 0)
        except (ValueError, TypeError):
            continue
        if not observed or not isfinite(price) or price <= 0:
            continue
        if not _quote_price_matches(price, quoted_price):
            continue
        if not _quote_within_fresh_window(current_ts, observed, max_age):
            report(quote.get("quote_source") or market, "execution_check", "stale")
            continue
        # Clamp a slightly future observation to the local clock so the regular
        # session boundary check cannot reject a fresh exchange timestamp.
        queued_at = pd.Timestamp(min(observed, current_ts), unit="s", tz="UTC")
        if equity_order_session_error(
            market, now=current.to_pydatetime(),
            queued_at=queued_at,
        ):
            continue
        accepted[key] = price
    return accepted


def filter_exit_prices(prices, equity_quotes, *, now, execution_mode):
    """Return prices usable for risk-reducing exits only.

    Entries keep the strict quote/price equality contract. Exits may use the
    receipt-clocked price already vetted by the caller even when the quote
    metadata/price snapshot disagrees slightly, so stale metadata can never
    strand a position (for example across the close).
    """
    if execution_mode != "live":
        return dict(prices)
    current_ts = pd.Timestamp(now).timestamp()
    max_age = equity_quote_max_age_seconds()
    exits = {}
    for key, price in prices.items():
        market = str(key).split(":", 1)[0]
        if market not in CALENDAR_BY_MARKET:
            if isfinite(float(price or 0)) and float(price or 0) > 0:
                exits[key] = price
            continue
        if not isfinite(price) or price <= 0:
            continue
        quote = equity_quotes.get(key) or {}
        observed = observation_time(quote)
        if not observed:
            # Never fabricate an exit price without a provider observation time.
            continue
        if not _quote_within_fresh_window(current_ts, observed, max_age):
            continue
        queued_at = pd.Timestamp(min(observed, current_ts), unit="s", tz="UTC")
        if equity_order_session_error(
            market, now=pd.Timestamp(now).to_pydatetime(),
            queued_at=queued_at,
        ):
            continue
        exits[key] = price
    return exits
