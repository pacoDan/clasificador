from __future__ import annotations

import pytest

from backend.ai.pool import AIProviderPool
from backend.models import AIProviderConfig, ProviderKind


def _make_provider(pid: str, name: str, concurrency: int = 1, priority: int = 10) -> AIProviderConfig:
    return AIProviderConfig(
        id=pid,
        name=name,
        kind=ProviderKind.MOCK,
        model="mock-v1",
        api_key=f"key-{pid}",
        max_concurrency=concurrency,
        rpm_limit=0,
        enabled=True,
        priority=priority,
    )


@pytest.mark.asyncio
async def test_pool_distributes_across_three_ais_and_fails_over_on_cooldown() -> None:
    pool = AIProviderPool()
    await pool.sync_providers(
        [
            _make_provider("ai1", "IA 1", concurrency=1, priority=10),
            _make_provider("ai2", "IA 2", concurrency=1, priority=10),
            _make_provider("ai3", "IA 3", concurrency=1, priority=10),
        ]
    )

    assert pool.enabled_count() == 3
    assert pool.total_capacity() == 3

    # Acquire 3 slots concurrently — each should come from a distinct AI
    p1 = await pool.acquire()
    p2 = await pool.acquire()
    p3 = await pool.acquire()
    assert {p1.id, p2.id, p3.id} == {"ai1", "ai2", "ai3"}

    # Simulate rate limit (429) on p1 -> put into cooldown, release p2 & p3 healthy
    await pool.release(p1.id, had_error=True, cooldown_seconds=30.0)
    await pool.release(p2.id)
    await pool.release(p3.id)

    # Next acquire must skip cooled-down p1 and select a healthy provider
    p_next = await pool.acquire()
    assert p_next.id != p1.id
    await pool.release(p_next.id)


@pytest.mark.asyncio
async def test_pool_works_with_single_ai_and_hot_swap() -> None:
    pool = AIProviderPool()
    p_single = _make_provider("only1", "Única IA", concurrency=1)
    await pool.sync_providers([p_single])

    picked = await pool.acquire()
    assert picked.id == "only1"
    await pool.release(picked.id)

    # Hot-swap: add a second key while running
    await pool.sync_providers([p_single, _make_provider("second", "Segunda IA", concurrency=2)])
    assert pool.enabled_count() == 2
    assert pool.total_capacity() == 3
