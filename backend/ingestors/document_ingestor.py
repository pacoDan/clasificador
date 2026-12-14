from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from backend.ingestors.base import BaseIngestor, PageAsset
from backend.local_engine import (
    DOC_EXTENSIONS,
    MARKDOWN_EXTENSIONS,
    MULTIMEDIA_EXTENSIONS,
    convert_file_locally,
)


class DirectDocumentIngestor(BaseIngestor):
    """Ingestor for Office docs, HTML/CSV/TXT, Markdown passthrough, and multimedia files.

    Converts files locally via `backend.local_engine` and yields a single ordered PageAsset
    with `precomputed_markdown`, so single-file jobs and folder batches support all document
    and multimedia formats seamlessly.
    """

    source_type = "document"
    supported_extensions = tuple(
        sorted(DOC_EXTENSIONS | MARKDOWN_EXTENSIONS | MULTIMEDIA_EXTENSIONS)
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
