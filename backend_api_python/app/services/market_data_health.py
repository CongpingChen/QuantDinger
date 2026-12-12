"""In-process health counters for strategy market-data providers."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ProviderStats:
    successes: int = 0
    failures: int = 0
    last_error: str = ""
    last_latency_ms: float = 0.0
    last_success_at: float = 0.0
    last_failure_at: float = 0.0
    rate_limited: int = 0

    def as_dict(self, provider: str, credential_id: int) -> dict[str, Any]:
        return {
            "provider": provider,
            "credentialId": int(credential_id),
            "successes": self.successes,
            "failures": self.failures,
            "rateLimited": self.rate_limited,
            "lastError": self.last_error,
            "lastLatencyMs": round(self.last_latency_ms, 2),
            "lastSuccessAt": self.last_success_at or None,
            "lastFailureAt": self.last_failure_at or None,
        }


class MarketDataHealth:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats: dict[tuple[str, int], ProviderStats] = {}

    def record(
        self,
        provider: str,
        credential_id: int,
        *,
        success: bool,
        latency_ms: float = 0.0,
        error: str = "",
    ) -> None:
        key = (str(provider or "unknown"), int(credential_id or 0))
        with self._lock:
            stats = self._stats.setdefault(key, ProviderStats())
            if latency_ms and float(latency_ms) > 0:
                stats.last_latency_ms = float(latency_ms)
            if success:
                stats.successes += 1
                stats.last_success_at = time.time()
                return
            stats.failures += 1
            stats.last_failure_at = time.time()
            stats.last_error = str(error or "unknown")[:200]
            if "rate" in stats.last_error.lower():
                stats.rate_limited += 1

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                stats.as_dict(provider, credential_id)
                for (provider, credential_id), stats in self._stats.items()
            ]
        return sorted(
            items,
            key=lambda item: (item["provider"], item["credentialId"]),
        )

    def reset(self) -> None:
        with self._lock:
            self._stats.clear()


_HEALTH = MarketDataHealth()


def get_market_data_health() -> MarketDataHealth:
    return _HEALTH
