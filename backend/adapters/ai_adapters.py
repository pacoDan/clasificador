from __future__ import annotations

import asyncio
import base64
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from backend.ingestors.base import PageAsset
from backend.models import AIProviderConfig, ProviderKind


class ProviderError(Exception):
    """Base error raised when calling an AI provider adapter."""


class ProviderRateLimitError(ProviderError):
    def __init__(self, message: str, retry_after_s: float = 15.0) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ProviderTransientError(ProviderError):
    """Retryable upstream failure (5xx, timeout, network glitch)."""


class ProviderPermanentError(ProviderError):
    """Non-retryable provider misconfiguration (401/403/400)."""


@dataclass(slots=True)
class AIInvocationRequest:
    """Normalized request consumed by every AIProviderAdapter."""

    system_prompt: str
    user_prompt: str
    image_path: Path | None = None
    mime_type: str = "image/png"
    page_asset: PageAsset | None = None
    role_label: str = "single"


def _encode_image_b64(image_path: Path) -> str:
    return base64.b64encode(image_path.read_bytes()).decode("ascii")


def _parse_retry_after(response: httpx.Response, default: float = 15.0) -> float:
    raw = response.headers.get("retry-after")
    if not raw:
        return default
    try:
        return max(1.0, min(120.0, float(raw)))
    except ValueError:
        return default


def _raise_for_status(provider_name: str, response: httpx.Response) -> None:
    code = response.status_code
    if 200 <= code < 300:
        return
    snippet = response.text[:400].strip()
    if code == 429:
        raise ProviderRateLimitError(
            f"[{provider_name}] Rate limit (429): {snippet}",
            retry_after_s=_parse_retry_after(response),
        )
    if code in {408, 409, 500, 502, 503, 504}:
        raise ProviderTransientError(f"[{provider_name}] Error temporal HTTP {code}: {snippet}")
    raise ProviderPermanentError(f"[{provider_name}] Error HTTP {code}: {snippet}")


class AIProviderAdapter(ABC):
    """Adapter contract translating AIInvocationRequest to a specific AI vendor API."""

    kind: ProviderKind

    @abstractmethod
    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        """Execute vision/text generation and return raw Markdown text."""


class GeminiAdapter(AIProviderAdapter):
    kind = ProviderKind.GEMINI

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        if not provider.api_key:
            raise ProviderPermanentError(f"[{provider.name}] Falta API key de Gemini.")

        base = (provider.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        url = f"{base}/models/{provider.model}:generateContent"

        parts: list[dict[str, Any]] = [{"text": req.user_prompt}]
        if image_b64:
            parts.append({"inline_data": {"mime_type": req.mime_type, "data": image_b64}})

        payload: dict[str, Any] = {
            "system_instruction": {"parts": [{"text": req.system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1},
        }

        response = await http.post(url, params={"key": provider.api_key}, json=payload)
        _raise_for_status(provider.name, response)
        data = response.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderTransientError(f"[{provider.name}] Respuesta vacía sin candidates.")
        out_parts = candidates[0].get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in out_parts).strip()
        if not text:
            raise ProviderTransientError(f"[{provider.name}] Respuesta de texto vacía.")
        return text


class OpenAICompatibleAdapter(AIProviderAdapter):
    """Covers OpenAI, OpenRouter, Groq, Together, Mistral, DeepSeek, Ollama, LM Studio & vLLM."""

    kind = ProviderKind.OPENAI_COMPATIBLE

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        base = (provider.base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base}/chat/completions"

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        if "openrouter.ai" in base:
            headers["HTTP-Referer"] = "http://localhost:5173"
            headers["X-Title"] = "Todos a MD"

        if image_b64:
            user_content: Any = [
                {"type": "text", "text": req.user_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{req.mime_type};base64,{image_b64}"},
                },
            ]
        else:
            user_content = req.user_prompt

        payload: dict[str, Any] = {
            "model": provider.model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": req.system_prompt},
                {"role": "user", "content": user_content},
            ],
        }

        response = await http.post(url, headers=headers, json=payload)
        _raise_for_status(provider.name, response)
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderTransientError(f"[{provider.name}] Respuesta vacía sin choices.")
        message = choices[0].get("message", {})
        content = message.get("content", "")
        if isinstance(content, list):
            text = "".join(
                item.get("text", "") for item in content if isinstance(item, dict)
            ).strip()
        else:
            text = str(content).strip()
        if not text:
            raise ProviderTransientError(f"[{provider.name}] Contenido vacío en respuesta.")
        return text


class AnthropicAdapter(AIProviderAdapter):
    kind = ProviderKind.ANTHROPIC

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        if not provider.api_key:
            raise ProviderPermanentError(f"[{provider.name}] Falta API key de Anthropic.")

        base = (provider.base_url or "https://api.anthropic.com").rstrip("/")
        url = f"{base}/v1/messages"

        content_blocks: list[dict[str, Any]] = []
        if image_b64:
            content_blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": req.mime_type,
                        "data": image_b64,
                    },
                }
            )
        content_blocks.append({"type": "text", "text": req.user_prompt})

        headers = {
            "x-api-key": provider.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": provider.model,
            "max_tokens": 4096,
            "temperature": 0.1,
            "system": req.system_prompt,
            "messages": [{"role": "user", "content": content_blocks}],
        }

        response = await http.post(url, headers=headers, json=payload)
        _raise_for_status(provider.name, response)
        data = response.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        if not text:
            raise ProviderTransientError(f"[{provider.name}] Respuesta vacía de Anthropic.")
        return text


class MockVisionAdapter(AIProviderAdapter):
    """Local zero-cost adapter for testing non-linear async timing, PlantUML, and ASCII output."""

    kind = ProviderKind.MOCK

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        page_asset = req.page_asset
        page_num = page_asset.page_number if page_asset else 1
        delay_s = 0.08 + ((page_num * 37) % 5) * 0.05
        if page_asset and (page_asset.has_vector_graphics or page_asset.has_embedded_images):
            delay_s += 0.08
        await asyncio.sleep(delay_s)

        if req.role_label == "unifier":
            return (
                f"## Página {page_num} (Unificada por 3 IAs)\n\n"
                + req.user_prompt.replace(
                    "Fusiona ambos en un único Markdown limpio respetando el orden exacto de lectura.",
                    "",
                ).strip()
            )

        extracted_text = (page_asset.text_hint if page_asset else "").strip()
        has_uml = bool(page_asset and page_asset.has_vector_graphics) or (page_num % 2 == 1)
        has_ascii = bool(page_asset and page_asset.has_embedded_images) or (page_num % 2 == 0)

        if req.role_label == "ocr":
            lines = [f"## Página {page_num}", ""]
            lines.append(extracted_text or f"Contenido textual extraído de la página {page_num}.")
            lines.append("")
            if has_uml:
                lines.append("[[VISUAL_1: Diagrama UML detectado]]")
            if has_ascii:
                lines.append("[[VISUAL_2: Gráfico / foto no-UML detectado]]")
            return "\n".join(lines).strip()

        if req.role_label == "diagrams":
            blocks: list[str] = []
            if has_uml:
                blocks.append(
                    "### [[VISUAL_1]]\n"
                    "```plantuml\n"
                    "@startuml\n"
                    f"title Flujo Detectado en Página {page_num}\n"
                    "actor Usuario\n"
                    'participant "PDF Adapter" as PDF\n'
                    'participant "AI Worker" as AI\n'
                    'database "libro.md" as MD\n'
                    f"Usuario -> PDF : Página {page_num}\n"
                    "PDF -> AI : PNG rasterizado\n"
                    "AI -> MD : Markdown + PlantUML\n"
                    "@enduml\n"
                    "```"
                )
            if has_ascii:
                blocks.append(
                    "### [[VISUAL_2]]\n"
                    "```ascii\n"
                    "+------------------------------------+\n"
                    f"|   FIGURA / FOTO - PÁGINA {page_num:<2d}        |\n"
                    "|      /\\      /\\      [::::::]      |\n"
                    "|     /  \\    /  \\     [::::::]      |\n"
                    "|____/____\\__/____\\____[______]______|\n"
                    "+------------------------------------+\n"
                    "```\n"
                    f"*Figura {page_num}: Representación ASCII generada para gráfico no-UML.*"
                )
            return "\n\n".join(blocks) if blocks else "SIN_GRAFICOS"

        sections: list[str] = [f"## Página {page_num}"]
        if extracted_text:
            sections.append(extracted_text)
        else:
            sections.append(
                f"Contenido procesado de la página **{page_num}** por `{provider.name}` (`{provider.model}`)."
            )

        if has_uml:
            sections.append(
                "```plantuml\n"
                "@startuml\n"
                f"title Diagrama UML - Página {page_num}\n"
                "start\n"
                f":Rasterizar página {page_num} a PNG;\n"
                ":Enviar imagen al Adapter IA;\n"
                ":Generar Markdown + PlantUML + ASCII;\n"
                ":Concatenar en orden exacto (1..N);\n"
                "stop\n"
                "@enduml\n"
                "```"
            )

        if has_ascii:
            sections.append(
                "```ascii\n"
                "+---------------------------------------+\n"
                f"|   ILUSTRACIÓN / FOTO (PÁGINA {page_num:<2d})      |\n"
                "|     .---------.       +---------+     |\n"
                "|    /  (o) (o)  \\ ---> |  Datos  |     |\n"
                "|   |      ^      |     |  Visual |     |\n"
                "|    \\   '---'   /      +---------+     |\n"
                "+---------------------------------------+\n"
                "```\n"
                f"*Figura {page_num}: Gráfico no-UML convertido a arte ASCII.*"
            )

        return "\n\n".join(sections)


class AIAdapterRegistry:
    """Extensible registry mapping ProviderKind -> AIProviderAdapter."""

    def __init__(self) -> None:
        self._adapters: dict[ProviderKind, AIProviderAdapter] = {}
        self.register(GeminiAdapter())
        self.register(OpenAICompatibleAdapter())
        self.register(AnthropicAdapter())
        self.register(MockVisionAdapter())

    def register(self, adapter: AIProviderAdapter) -> None:
        self._adapters[adapter.kind] = adapter

    def resolve(self, kind: ProviderKind) -> AIProviderAdapter:
        adapter = self._adapters.get(kind)
        if adapter is None:
            raise ProviderPermanentError(f"No hay adapter registrado para el proveedor '{kind}'.")
        return adapter

    def registered_kinds(self) -> list[ProviderKind]:
        return list(self._adapters.keys())
