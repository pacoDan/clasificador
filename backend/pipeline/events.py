from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator
from typing import Any


class EventBus:
    """Lightweight in-process pub/sub bus powering real-time Server-Sent Events (SSE)."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    async def publish(self, job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        message = {"event": event_type, "data": payload}
        targets = list(self._subscribers.get(job_id, ())) + list(self._subscribers.get("*", ()))
        for queue in targets:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                pass

    async def subscribe(
        self,
        channel: str,
        *,
        heartbeat_seconds: float = 15.0,
    ) -> AsyncIterator[str]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers[channel].add(queue)
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
                    event = msg["event"]
                    data = json.dumps(msg["data"], ensure_ascii=False)
                    yield f"event: {event}\ndata: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self._subscribers[channel].discard(queue)
            if not self._subscribers[channel]:
                self._subscribers.pop(channel, None)
