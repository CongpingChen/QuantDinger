"""Explicit market-data provider context for strategy-scoped data access.

The context only carries identifiers and provider choices. Credentials are
resolved separately so secrets never travel through caches or logs.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional

PROVIDERS = frozenset({"system", "alpaca", "alpaca_system"})
ALPACA_SUPPORTED_FEEDS = frozenset({"iex"})
ADJUSTMENTS = frozenset({"raw", "split", "dividend", "all"})


class MarketDataContextError(ValueError):
    """A stable, user-actionable market-data context error."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code or "marketData.invalidContext")
        self.message = str(message or "")
        super().__init__(self.code)


@dataclass(frozen=True)
class MarketDataContext:
    """Provider selection and tenant identity for one market-data request."""

    provider: str = "system"
    user_id: int = 0
    credential_id: int = 0
    feed: str = "iex"
    adjustment: str = "raw"

    @property
    def is_alpaca(self) -> bool:
        return self.provider in {"alpaca", "alpaca_system"}

    @property
    def allows_fallback(self) -> bool:
        """Alpaca-first with the system (Yahoo/Finnhub) provider as fallback."""
        return self.provider == "alpaca_system"

    def cache_suffix(self) -> str:
        """Return a cache-safe identity segment; never contains secrets."""
        if not self.is_alpaca:
            return "system"
        return (
            f"{self.provider}:{int(self.credential_id)}:{self.feed}:{self.adjustment}"
        )

    def public_metadata(self) -> dict[str, Any]:
        """Return provider metadata safe to expose in API responses and logs."""
        if not self.is_alpaca:
            return {
                "provider": "system",
                "feed": "",
                "volumeScope": "consolidated",
                "consolidated": True,
                "warning": "",
            }
        return {
            "provider": "alpaca_system" if self.allows_fallback else "alpaca",
            "feed": self.feed,
            "volumeScope": self.feed,
            # IEX is a single-venue feed and is not consolidated market volume.
            "consolidated": False,
            "warning": (
                "Alpaca IEX volume is not consolidated market volume; "
                "volume-based signals may be materially distorted."
                + (" Requests fall back to the system provider when Alpaca has no data." if self.allows_fallback else "")
            ),
        }

    def replace(self, **changes: Any) -> "MarketDataContext":
        return replace(self, **changes)


def system_context() -> MarketDataContext:
    """Return the default provider context unchanged by any Alpaca settings."""
    return MarketDataContext()


def normalize_context(
    value: Optional[MarketDataContext | Mapping[str, Any]] = None,
) -> MarketDataContext:
    """Validate and canonicalize a provider context.

    `None` always maps to the existing system provider, which keeps every
    current call site behavior-identical.
    """
    if value is None:
        return system_context()
    if isinstance(value, MarketDataContext):
        context = value
    elif isinstance(value, Mapping):
        context = MarketDataContext(
            provider=value.get("provider", "system"),
            user_id=value.get("user_id", value.get("userId", 0)),
            credential_id=value.get(
                "credential_id", value.get("credentialId", 0)
            ),
            feed=value.get("feed", "iex"),
            adjustment=value.get("adjustment", "raw"),
        )
    else:
        raise MarketDataContextError("marketData.invalidContext")

    try:
        provider = str(context.provider or "system").strip().lower()
        feed = str(context.feed or "iex").strip().lower()
        adjustment = str(context.adjustment or "raw").strip().lower()
        user_id = int(context.user_id or 0)
        credential_id = int(context.credential_id or 0)
    except (TypeError, ValueError) as exc:
        raise MarketDataContextError("marketData.invalidContext") from exc

    if provider not in PROVIDERS:
        raise MarketDataContextError("marketData.unsupportedProvider")
    if adjustment not in ADJUSTMENTS:
        raise MarketDataContextError("marketData.unsupportedAdjustment")

    if provider in {"alpaca", "alpaca_system"}:
        if feed not in ALPACA_SUPPORTED_FEEDS:
            # Only the IEX feed is available without a SIP subscription.
            raise MarketDataContextError(
                "marketData.alpacaSipRequired",
                "Alpaca SIP data requires a paid subscription; only IEX is supported.",
            )
        if user_id <= 0 or credential_id <= 0:
            raise MarketDataContextError("marketData.credentialRequired")
    else:
        feed = "iex"

    return MarketDataContext(
        provider=provider,
        user_id=user_id,
        credential_id=credential_id,
        feed=feed,
        adjustment=adjustment,
    )
