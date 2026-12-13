from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from backend.ingestors.base import BaseIngestor, PageAsset
from backend.ingestors.image_ingestor import ImageIngestor
from backend.ingestors.pdf_ingestor import PdfIngestor
from backend.ingestors.registry import get_ingestor_for_file, supported_extensions

# Explicit Adapter aliases so consumers can program against DocumentSourceAdapter
DocumentSourceAdapter = BaseIngestor
PdfSourceAdapter = PdfIngestor
ImageSourceAdapter = ImageIngestor


class DocxSourceAdapter(DocumentSourceAdapter):
    """Future extension point for Microsoft Word (.docx) documents.

    Implement `count_pages` and `iter_pages` (e.g., via LibreOffice headless -> PDF -> PdfSourceAdapter
    or python-docx hybrid extraction) and register in `backend/ingestors/registry.py`.
    """

    source_type = "docx"
    supported_extensions = (".docx",)

    def count_pages(self, source_path: Path) -> int:
        raise NotImplementedError("DocxSourceAdapter está preparado para la siguiente fase.")

    async def iter_pages(
        self,
        source_path: Path,
        output_dir: Path,
        *,
        dpi: int = 160,
        image_format: str = "png",
        render_workers: int = 4,
    ) -> AsyncIterator[PageAsset]:
        raise NotImplementedError("DocxSourceAdapter está preparado para la siguiente fase.")
        if False:  # pragma: no cover
            yield  # type: ignore[misc]


__all__ = [
    "DocumentSourceAdapter",
    "PdfSourceAdapter",
    "ImageSourceAdapter",
    "DocxSourceAdapter",
    "PageAsset",
    "get_ingestor_for_file",
    "supported_extensions",
]
