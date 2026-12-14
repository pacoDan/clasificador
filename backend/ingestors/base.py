from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class PageAsset:
    """Normalized page representation emitted by any document ingestor."""

    page_number: int
    image_path: Path | None
    mime_type: str
    width: int
    height: int
    text_hint: str = ""
    has_vector_graphics: bool = False
    has_embedded_images: bool = False
    source_path: Path | None = None
    rendered_pdf_path: Path | None = None
    precomputed_markdown: str | None = None
    precomputed_provider: str | None = None
    local_markdown_override: str | None = None
    local_provider_override: str | None = None


class BaseIngestor(ABC):
    """Extensible contract for converting source files into ordered page images.

    Future sources (DOCX, PPTX, folder batch of mixed files) only need to implement
    this interface and register in `registry.py` without modifying the AI pipeline
    or the ordered Markdown assembler.
    """

    source_type: str = "generic"
    supported_extensions: tuple[str, ...] = ()

    @abstractmethod
    def count_pages(self, source_path: Path) -> int:
        """Return total page count quickly so ordered slots 1..N can be pre-created."""

    @abstractmethod
    async def iter_pages(
        self,
        source_path: Path,
        output_dir: Path,
        *,
        dpi: int = 160,
        image_format: str = "png",
        render_workers: int = 4,
    ) -> AsyncIterator[PageAsset]:
        """Yield rendered PageAsset objects incrementally as soon as each page is ready."""
        if False:  # pragma: no cover - typing helper for AsyncIterator
            yield  # type: ignore[misc]
