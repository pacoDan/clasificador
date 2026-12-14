from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from PIL import Image, ImageOps

from backend.ingestors.base import BaseIngestor, PageAsset


def _normalize_image(source_path: Path, output_dir: Path) -> PageAsset:
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / "page_0001.png"

    with Image.open(source_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in {"RGB", "L"}:
            img = img.convert("RGB")
        img.save(out_path, format="PNG")
        width, height = img.size

    return PageAsset(
        page_number=1,
        image_path=out_path,
        mime_type="image/png",
        width=width,
        height=height,
        text_hint="",
        has_vector_graphics=False,
        has_embedded_images=True,
        source_path=source_path,
    )


class ImageIngestor(BaseIngestor):
    """Ingestor for standalone images and photos of notes (PNG/JPG/WEBP/TIFF/BMP/GIF)."""

    source_type = "image"
    supported_extensions = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".gif")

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
        asset = await asyncio.to_thread(_normalize_image, source_path, output_dir)
        yield asset
