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


def _clean_api_key(provider_name: str, raw_key: str) -> str:
    cleaned = (raw_key or "").strip().strip('"').strip("'").strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    if cleaned.startswith("tmd_"):
        raise ProviderPermanentError(
            f"[{provider_name}] API key inválida: '{cleaned[:8]}...' es una Client API Key "
            "interna de Todos a MD (para vistas externas), no una API key del proveedor de IA."
        )
    return cleaned


def _extract_error_snippet(response: httpx.Response) -> str:
    try:
        data = response.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])[:400].strip()
            if isinstance(err, str) and err.strip():
                return err[:400].strip()
            if isinstance(data.get("message"), str) and data["message"].strip():
                return data["message"][:400].strip()
    except Exception:
        pass
    return response.text[:400].strip()


def _raise_for_status(provider_name: str, response: httpx.Response) -> None:
    code = response.status_code
    if 200 <= code < 300:
        return
    snippet = _extract_error_snippet(response)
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

    @staticmethod
    def _normalize_model(raw_model: str) -> str:
        model = (raw_model or "").strip()
        for prefix in ("publishers/google/models/", "models/"):
            if model.startswith(prefix):
                model = model[len(prefix) :]
        return model or "gemini-flash-latest"

    @classmethod
    def _build_url(cls, base_url: str, raw_model: str) -> str:
        model = cls._normalize_model(raw_model)
        base = (base_url or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
        if base.endswith(":generateContent"):
            return base
        if "aiplatform.googleapis.com" in base:
            if base.endswith("/models"):
                return f"{base}/{model}:generateContent"
            if "/publishers/google" in base:
                return f"{base}/models/{model}:generateContent"
            return f"{base}/publishers/google/models/{model}:generateContent"
        if base.endswith("/models"):
            return f"{base}/{model}:generateContent"
        return f"{base}/models/{model}:generateContent"

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        api_key = _clean_api_key(provider.name, provider.api_key)
        if not api_key:
            raise ProviderPermanentError(f"[{provider.name}] Falta API key de Gemini.")

        url = self._build_url(provider.base_url, provider.model)

        parts: list[dict[str, Any]] = [{"text": req.user_prompt}]
        if image_b64:
            parts.append({"inlineData": {"mimeType": req.mime_type, "data": image_b64}})

        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0.1},
        }
        if req.system_prompt.strip():
            payload["systemInstruction"] = {"parts": [{"text": req.system_prompt}]}

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        response = await http.post(url, headers=headers, json=payload)
        _raise_for_status(provider.name, response)
        data = response.json()

        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            block_reason = feedback.get("blockReason")
            detail = f" (blockReason={block_reason})" if block_reason else ""
            raise ProviderTransientError(
                f"[{provider.name}] Respuesta vacía sin candidates{detail}."
            )
        out_parts = candidates[0].get("content", {}).get("parts") or []
        non_thought = [p.get("text", "") for p in out_parts if isinstance(p, dict) and not p.get("thought")]
        text = "".join(non_thought).strip()
        if not text:
            text = "".join(p.get("text", "") for p in out_parts if isinstance(p, dict)).strip()
        if not text:
            finish = candidates[0].get("finishReason")
            detail = f" (finishReason={finish})" if finish else ""
            raise ProviderTransientError(
                f"[{provider.name}] Respuesta de texto vacía{detail}."
            )
        return text


_CLOUD_OPENAI_HOSTS = (
    "api.openai.com",
    "openrouter.ai",
    "api.groq.com",
    "api.mistral.ai",
    "api.deepseek.com",
    "api.together.xyz",
    "api.x.ai",
    "generativelanguage.googleapis.com",
)


class OpenAICompatibleAdapter(AIProviderAdapter):
    """Covers OpenAI, OpenRouter, Groq, Together, Mistral, DeepSeek, Ollama, LM Studio & vLLM."""

    kind = ProviderKind.OPENAI_COMPATIBLE

    @staticmethod
    def _build_url(base_url: str) -> tuple[str, str]:
        base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base, base
        if base in {
            "https://api.openai.com",
            "https://openrouter.ai/api",
            "https://api.groq.com/openai",
            "https://api.mistral.ai",
            "https://api.deepseek.com",
            "https://api.x.ai",
        }:
            base = f"{base}/v1"
        return base, f"{base}/chat/completions"

    @staticmethod
    def _supports_custom_temperature(model: str) -> bool:
        m = (model or "").strip().lower().split("/")[-1]
        return not (
            m.startswith("o1")
            or m.startswith("o3")
            or m.startswith("o4")
            or m.startswith("gpt-5")
        )

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        base, url = self._build_url(provider.base_url)
        api_key = _clean_api_key(provider.name, provider.api_key)
        if not api_key and any(host in base.lower() for host in _CLOUD_OPENAI_HOSTS):
            raise ProviderPermanentError(
                f"[{provider.name}] Falta API key para el endpoint '{base}'."
            )

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if "openrouter.ai" in base.lower():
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

        messages: list[dict[str, Any]] = []
        if req.system_prompt.strip():
            messages.append({"role": "system", "content": req.system_prompt})
        messages.append({"role": "user", "content": user_content})

        payload: dict[str, Any] = {
            "model": provider.model.strip(),
            "messages": messages,
        }
        if self._supports_custom_temperature(provider.model):
            payload["temperature"] = 0.1

        response = await http.post(url, headers=headers, json=payload)
        _raise_for_status(provider.name, response)
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderTransientError(f"[{provider.name}] Respuesta vacía sin choices.")
        message = choices[0].get("message", {}) or {}
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type", "text") in {"text", "output_text"}
            ).strip()
        elif content is None:
            refusal = message.get("refusal")
            if refusal:
                raise ProviderPermanentError(f"[{provider.name}] Solicitud rechazada: {refusal}")
            text = ""
        else:
            text = str(content).strip()
        if not text:
            raise ProviderTransientError(f"[{provider.name}] Contenido vacío en respuesta.")
        return text


class AnthropicAdapter(AIProviderAdapter):
    kind = ProviderKind.ANTHROPIC

    @staticmethod
    def _build_url(base_url: str) -> str:
        base = (base_url or "https://api.anthropic.com").strip().rstrip("/")
        if base.endswith("/v1/messages"):
            return base
        if base.endswith("/v1"):
            return f"{base}/messages"
        return f"{base}/v1/messages"

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        api_key = _clean_api_key(provider.name, provider.api_key)
        if not api_key:
            raise ProviderPermanentError(f"[{provider.name}] Falta API key de Anthropic.")

        url = self._build_url(provider.base_url)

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
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": provider.model.strip(),
            "max_tokens": 4096,
            "temperature": 0.1,
            "messages": [{"role": "user", "content": content_blocks}],
        }
        if req.system_prompt.strip():
            payload["system"] = req.system_prompt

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


class LocalProcessorAdapter(AIProviderAdapter):
    """100% local PC processor using PyMuPDF4LLM + RapidOCR/Windows OCR + Pillow ASCII."""

    kind = ProviderKind.LOCAL

    async def invoke(
        self,
        http: httpx.AsyncClient,
        provider: AIProviderConfig,
        req: AIInvocationRequest,
        image_b64: str | None,
    ) -> str:
        from backend.local_engine import (
            PDF_EXTENSIONS,
            VECTOR_MEDIA_EXTENSIONS,
            convert_file_locally,
            extract_image_local_markdown,
            extract_pdf_page_local_markdown,
        )

        page_asset = req.page_asset
        if req.role_label == "unifier":
            return req.user_prompt.replace(
                "Fusiona ambos en un único Markdown limpio respetando el orden exacto de lectura.",
                "",
            ).strip()

        if page_asset and page_asset.precomputed_markdown is not None:
            return page_asset.precomputed_markdown
        if page_asset and page_asset.local_markdown_override is not None:
            return page_asset.local_markdown_override

        if req.role_label == "diagrams":
            return "SIN_GRAFICOS"

        model_flags = (provider.model or "").lower()
        enable_ocr = "no-ocr" not in model_flags
        include_ascii = "no-ascii" not in model_flags

        source_path = page_asset.source_path if page_asset else None
        rendered_pdf = page_asset.rendered_pdf_path if page_asset else None
        img_path = req.image_path or (page_asset.image_path if page_asset else None)

        # For 1-page structured modern Office / SVG docs in LOCAL mode, preserve exact headings/tables
        # while the page PNG image was already rendered first for visual inspection & OCR.
        if (
            source_path
            and source_path.exists()
            and source_path.suffix.lower()
            in ({".docx", ".docm", ".dotx", ".pptx", ".pptm", ".ppsx", ".potx", ".xlsx", ".xlsm", ".xltx"} | VECTOR_MEDIA_EXTENSIONS)
            and rendered_pdf
            and rendered_pdf.exists()
            and page_asset
            and page_asset.page_number == 1
        ):
            import pymupdf

            with pymupdf.open(rendered_pdf) as pdf_doc:
                single_page = pdf_doc.page_count == 1
            if single_page:
                md_text, _label = await asyncio.to_thread(
                    convert_file_locally,
                    source_path,
                    enable_ocr=enable_ocr,
                    include_ascii=include_ascii,
                )
                return md_text

        pdf_source = (
            rendered_pdf
            if rendered_pdf and rendered_pdf.exists()
            else (source_path if source_path and source_path.suffix.lower() in PDF_EXTENSIONS and source_path.exists() else None)
        )
        if pdf_source is not None:
            md_text, _label = await asyncio.to_thread(
                extract_pdf_page_local_markdown,
                pdf_source,
                page_asset.page_number if page_asset else 1,
                img_path,
                enable_ocr=enable_ocr,
                include_ascii=include_ascii,
            )
            return md_text

        if img_path and img_path.exists():
            title = source_path.stem if source_path else img_path.stem
            if page_asset and source_path and source_path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
                title = f"{source_path.stem} — Frame {page_asset.page_number}"
            md_text, _label = await asyncio.to_thread(
                extract_image_local_markdown,
                img_path,
                title=title,
                enable_ocr=enable_ocr,
                include_ascii=include_ascii,
            )
            return md_text

        if page_asset and page_asset.text_hint:
            return page_asset.text_hint

        return "*Sin contenido detectable por el motor local.*"


class AIAdapterRegistry:
    """Extensible registry mapping ProviderKind -> AIProviderAdapter."""

    def __init__(self) -> None:
        self._adapters: dict[ProviderKind, AIProviderAdapter] = {}
        self.register(GeminiAdapter())
        self.register(OpenAICompatibleAdapter())
        self.register(AnthropicAdapter())
        self.register(LocalProcessorAdapter())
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
