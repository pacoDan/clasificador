from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from backend.adapters.ai_adapters import (
    AIAdapterRegistry,
    AIInvocationRequest,
    AIProviderAdapter,
    ProviderError,
    ProviderPermanentError,
    ProviderRateLimitError,
    ProviderTransientError,
    _encode_image_b64,
)
from backend.ingestors.base import PageAsset
from backend.models import AIProviderConfig, ProviderKind


class AIProviderClient:
    """Facade over AIAdapterRegistry with a shared HTTP/2 connection pool."""

    def __init__(
        self,
        timeout_seconds: int = 120,
        registry: AIAdapterRegistry | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.registry = registry or AIAdapterRegistry()
        self._http = httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(timeout_seconds, connect=15.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=60),
        )

    def register_adapter(self, adapter: AIProviderAdapter) -> None:
        """Register or override a provider adapter at runtime."""
        self.registry.register(adapter)

    async def close(self) -> None:
        await self._http.aclose()

    async def generate(
        self,
        provider: AIProviderConfig,
        *,
        system_prompt: str,
        user_prompt: str,
        image_path: Path | None = None,
        mime_type: str = "image/png",
        page_asset: PageAsset | None = None,
        role_label: str = "single",
    ) -> str:
        adapter = self.registry.resolve(provider.kind)
        image_b64 = (
            await asyncio.to_thread(_encode_image_b64, image_path)
            if image_path is not None and provider.kind not in {ProviderKind.MOCK, ProviderKind.LOCAL}
            else None
        )
        req = AIInvocationRequest(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            image_path=image_path,
            mime_type=mime_type,
            page_asset=page_asset,
            role_label=role_label,
        )
        try:
            return await adapter.invoke(self._http, provider, req, image_b64)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            raise ProviderTransientError(
                f"[{provider.name}] Error de red/timeout: {exc}"
            ) from exc

    async def test_provider(self, provider: AIProviderConfig) -> str:
        """Perform a lightweight connectivity & credential check for one AI provider."""
        if provider.kind == ProviderKind.LOCAL:
            return "Motor local listo (no requiere API key)."
        if provider.kind == ProviderKind.MOCK:
            return "Mock local listo (demo sin costo)."
        return await self.generate(
            provider,
            system_prompt="Responde únicamente con OK.",
            user_prompt="Verificación de conexión. Responde solo OK.",
            image_path=None,
            role_label="healthcheck",
        )


__all__ = [
    "AIProviderClient",
    "ProviderError",
    "ProviderRateLimitError",
    "ProviderTransientError",
    "ProviderPermanentError",
]
