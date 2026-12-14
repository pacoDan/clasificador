from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field

from backend.models import AIProviderConfig


@dataclass
class _ProviderRuntime:
    config: AIProviderConfig
    in_flight: int = 0
    total_requests: int = 0
    total_errors: int = 0
    cooldown_until: float = 0.0
    recent_timestamps: deque[float] = field(default_factory=deque)

    def prune_rpm(self, now: float) -> None:
        cutoff = now - 60.0
        while self.recent_timestamps and self.recent_timestamps[0] < cutoff:
            self.recent_timestamps.popleft()

    def cooldown_remaining(self, now: float) -> float:
        return max(0.0, self.cooldown_until - now)

    def rpm_wait_seconds(self, now: float) -> float:
        if self.config.rpm_limit <= 0:
            return 0.0
        self.prune_rpm(now)
        if len(self.recent_timestamps) < self.config.rpm_limit:
            return 0.0
        oldest = self.recent_timestamps[0]
        return max(0.05, 60.0 - (now - oldest))

    def is_ready(self, now: float) -> bool:
        if not self.config.enabled:
            return False
        if self.in_flight >= self.config.max_concurrency:
            return False
        if self.cooldown_until > now:
            return False
        if self.rpm_wait_seconds(now) > 0:
            return False
        return True

    def score(self, preferred_tier: str | None = None) -> tuple[int, float, int, int]:
        """Prefer matching model tier, then least-utilized slot, then priority, then fewest requests."""
        utilization = self.in_flight / max(1, self.config.max_concurrency)
        tier_penalty = 0
        if preferred_tier:
            from backend.pipeline.routing import ModelTier, infer_provider_tier

            order = {
                ModelTier.SMALL.value: 0,
                ModelTier.MEDIUM.value: 1,
                ModelTier.BEST_CNN.value: 2,
            }
            prov_tier = infer_provider_tier(self.config.model, self.config.kind.value).value
            target_rank = order.get(preferred_tier, 1)
            prov_rank = order.get(prov_tier, 1)
            # Prefer exact tier match (0); prefer upgrading slightly over downgrading for best_cnn
            tier_penalty = abs(prov_rank - target_rank)
        return (tier_penalty, utilization, self.config.priority, self.total_requests)


class AIProviderPool:
    """Hot-swappable, rate-limit-aware pool of 1..N AI providers / API keys.

    Supports:
    - Running with a single AI provider or N providers/API keys in parallel.
    - Hot-adding, editing, enabling, disabling, or rotating API keys mid-flight.
    - Automatic least-busy load balancing across healthy keys.
    - Automatic cooldown + failover when a key returns 429 or transient errors.
    """

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._providers: dict[str, _ProviderRuntime] = {}

    async def sync_providers(self, configs: list[AIProviderConfig]) -> None:
        async with self._cond:
            new_ids = {c.id for c in configs}
            for stale_id in list(self._providers.keys()):
                if stale_id not in new_ids:
                    del self._providers[stale_id]

            for cfg in configs:
                existing = self._providers.get(cfg.id)
                if existing is not None:
                    # If user replaced the API key or re-enabled it, clear any old cooldown
                    if existing.config.api_key != cfg.api_key or (
                        not existing.config.enabled and cfg.enabled
                    ):
                        existing.cooldown_until = 0.0
                    existing.config = cfg
                else:
                    self._providers[cfg.id] = _ProviderRuntime(config=cfg)

            self._cond.notify_all()

    def enabled_count(self) -> int:
        return sum(1 for rt in self._providers.values() if rt.config.enabled)

    def total_capacity(self) -> int:
        return sum(
            rt.config.max_concurrency for rt in self._providers.values() if rt.config.enabled
        )

    def runtime_stats(self, provider_id: str) -> dict[str, float | int]:
        rt = self._providers.get(provider_id)
        if rt is None:
            return {}
        now = time.monotonic()
        return {
            "in_flight": rt.in_flight,
            "total_requests": rt.total_requests,
            "total_errors": rt.total_errors,
            "cooldown_remaining_s": round(rt.cooldown_remaining(now), 1),
        }

    async def acquire(
        self,
        *,
        exclude_ids: set[str] | None = None,
        prefer_distinct_from: set[str] | None = None,
        preferred_tier: str | None = None,
    ) -> AIProviderConfig:
        """Wait for and reserve one execution slot on the best available AI provider."""
        exclude = exclude_ids or set()
        prefer_distinct = prefer_distinct_from or set()

        async with self._cond:
            while True:
                enabled = [rt for rt in self._providers.values() if rt.config.enabled]
                if not enabled:
                    raise RuntimeError(
                        "No hay proveedores de IA habilitados. Agrega o activa al menos una API key."
                    )

                candidates = [rt for rt in enabled if rt.config.id not in exclude]
                if not candidates:
                    # If all enabled providers were excluded (e.g., only 1 key configured), fall back
                    candidates = enabled

                now = time.monotonic()
                ready = [rt for rt in candidates if rt.is_ready(now)]

                if ready:
                    # If caller wants distinct AIs (e.g., 3-AI specialist mode), prefer ones not yet used
                    distinct_ready = [
                        rt for rt in ready if rt.config.id not in prefer_distinct
                    ]
                    pool_to_pick = distinct_ready or ready
                    chosen = min(pool_to_pick, key=lambda rt: rt.score(preferred_tier=preferred_tier))
                    chosen.in_flight += 1
                    chosen.total_requests += 1
                    if chosen.config.rpm_limit > 0:
                        chosen.recent_timestamps.append(now)
                    return chosen.config

                # Compute shortest wake-up delay (for cooldown or RPM window)
                waits: list[float] = []
                for rt in candidates:
                    if rt.in_flight < rt.config.max_concurrency:
                        cd = rt.cooldown_remaining(now)
                        rpm_w = rt.rpm_wait_seconds(now)
                        w = max(cd, rpm_w)
                        if w > 0:
                            waits.append(w)

                if waits:
                    timeout = min(min(waits), 2.0)
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await self._cond.wait()

    async def release(
        self,
        provider_id: str,
        *,
        had_error: bool = False,
        cooldown_seconds: float = 0.0,
    ) -> None:
        async with self._cond:
            rt = self._providers.get(provider_id)
            if rt is not None:
                rt.in_flight = max(0, rt.in_flight - 1)
                if had_error:
                    rt.total_errors += 1
                if cooldown_seconds > 0:
                    rt.cooldown_until = max(
                        rt.cooldown_until, time.monotonic() + cooldown_seconds
                    )
            self._cond.notify_all()
