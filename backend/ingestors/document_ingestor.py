from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from backend.ingestors.base import BaseIngestor, PageAsset
from backend.local_engine import (
    AUDIO_EXTENSIONS,
    MARKDOWN_EXTENSIONS,
    TEXT_DOC_EXTENSIONS,
    convert_file_locally,
)


class DirectDocumentIngestor(BaseIngestor):
    """Ingestor for text, CSV, HTML, JSON/code, Markdown passthrough, and audio metadata files.

    Visual documents (PDF, Office .doc/.docx/.ppt/.pptx/.xls/.xlsx/.odt/.odp/.ods/.rtf,
    eBooks, SVG) and videos are routed through VisualDocumentIngestor / VideoKeyframeIngestor
    so they are converted FIRST to PNG images and THEN to Markdown.
    """

    source_type = "document"
    supported_extensions = tuple(
        sorted(TEXT_DOC_EXTENSIONS | MARKDOWN_EXTENSIONS | AUDIO_EXTENSIONS)
    )

    def count_pages(self, source_path: Path) -> int:
        return 1

    async def iter_pages(
        self,
        source_path: Path,
        output_dir: Path,
        *,
        dpi: int = 160,
        image_format: str = "png",
        render_workers: int = 4,
    ) -> AsyncIterator[PageAsset]:
        md_content, label = await asyncio.to_thread(
            convert_file_locally,
            source_path,
            enable_ocr=True,
            include_ascii=True,
            dpi=dpi,
        )
        yield PageAsset(
            page_number=1,
            image_path=None,
            mime_type="text/markdown",
            width=0,
            height=0,
            text_hint=md_content[:1500],
            source_path=source_path,
            precomputed_markdown=md_content,
            precomputed_provider=label,
        )
