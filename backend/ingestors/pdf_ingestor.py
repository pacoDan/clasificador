from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pymupdf  # PyMuPDF (C-level MuPDF engine)

from backend.ingestors.base import BaseIngestor, PageAsset


def _render_single_pdf_page(
    source_path: Path,
    output_dir: Path,
    page_number: int,
    dpi: int,
    image_format: str,
) -> PageAsset:
    """Render one 1-indexed PDF page to PNG/JPEG/WEBP cleanly in a worker thread.

    Opening via context manager guarantees zero leaked file descriptors on Windows
    and full thread safety across parallel workers.
    """
    fmt = image_format.lower().strip(".")
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in {"png", "jpeg", "webp"}:
        fmt = "png"

    mime_map = {
        "png": "image/png",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
    }
    ext = "jpg" if fmt == "jpeg" else fmt
    out_path = output_dir / f"page_{page_number:04d}.{ext}"

    with pymupdf.open(source_path) as doc:
        page = doc.load_page(page_number - 1)
        text_hint = (page.get_text("text") or "").strip()[:1500]
        has_images = len(page.get_images(full=False)) > 0
        has_drawings = len(page.get_drawings()) > 0

        pix = page.get_pixmap(dpi=dpi, alpha=False)
        if fmt == "png":
            pix.save(str(out_path))
        else:
            # Use Pillow when JPEG/WEBP is explicitly requested
            from PIL import Image

            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            save_kwargs = {"quality": 90} if fmt in {"jpeg", "webp"} else {}
            img.save(out_path, format=fmt.upper(), **save_kwargs)

        return PageAsset(
            page_number=page_number,
            image_path=out_path,
            mime_type=mime_map[fmt],
            width=pix.width,
            height=pix.height,
            text_hint=text_hint,
            has_vector_graphics=has_drawings,
            has_embedded_images=has_images,
            source_path=source_path,
        )


class PdfIngestor(BaseIngestor):
    """High-speed streaming PDF rasterizer backed by PyMuPDF."""

    source_type = "pdf"
    supported_extensions = (".pdf",)

    def count_pages(self, source_path: Path) -> int:
        with pymupdf.open(source_path) as doc:
            return doc.page_count

    async def iter_pages(
        self,
        source_path: Path,
        output_dir: Path,
        *,
        dpi: int = 160,
        image_format: str = "png",
        render_workers: int = 4,
    ) -> AsyncIterator[PageAsset]:
        output_dir.mkdir(parents=True, exist_ok=True)
        total_pages = self.count_pages(source_path)
        if total_pages <= 0:
            return

        loop = asyncio.get_running_loop()
        workers = max(1, min(render_workers, total_pages))
        prefetch = max(workers * 2, 4)

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdf-render") as pool:
            pending: dict[int, asyncio.Future[PageAsset]] = {}
            next_to_submit = 1

            def submit_until_full() -> None:
                nonlocal next_to_submit
                while next_to_submit <= total_pages and len(pending) < prefetch:
                    page_num = next_to_submit
                    pending[page_num] = loop.run_in_executor(
                        pool,
                        _render_single_pdf_page,
                        source_path,
                        output_dir,
                        page_num,
                        dpi,
                        image_format,
                    )
                    next_to_submit += 1

            submit_until_full()

            while pending:
                done, _ = await asyncio.wait(
                    pending.values(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                done_page_nums = [
                    pnum for pnum, fut in pending.items() if fut in done
                ]
                # Emit completed pages in ascending page_number order among the ready batch
                for pnum in sorted(done_page_nums):
                    fut = pending.pop(pnum)
                    asset = await fut
                    submit_until_full()
                    yield asset
