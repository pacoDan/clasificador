from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

from PIL import Image, ImageOps

from backend.ingestors.base import BaseIngestor, PageAsset
from backend.local_engine import IMAGE_EXTENSIONS, find_ffmpeg_path


def decode_image_frames(source_path: Path, output_dir: Path) -> list[Path]:
    """Decode any image (including multi-page TIFF or HEIC/AVIF via ffmpeg) into PNG files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    try:
        with Image.open(source_path) as img:
            n_frames = getattr(img, "n_frames", 1)
            # Only treat multi-page TIFF as multi-page; animated GIFs take frame 0
            page_count = n_frames if source_path.suffix.lower() in {".tif", ".tiff"} and n_frames > 1 else 1
            for idx in range(page_count):
                if page_count > 1:
                    img.seek(idx)
                frame = ImageOps.exif_transpose(img.copy())
                if frame.mode not in {"RGB", "L"}:
                    frame = frame.convert("RGB")
                out_path = output_dir / f"page_{idx + 1:04d}.png"
                frame.save(out_path, format="PNG")
                frames.append(out_path)
            return frames
    except Exception:
        pass

    # Fallback via ffmpeg for formats Pillow cannot natively decode (e.g., HEIC/HEIF/AVIF)
    ffmpeg = find_ffmpeg_path()
    if ffmpeg:
        out_path = output_dir / "page_0001.png"
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source_path.resolve()), str(out_path)],
                capture_output=True,
                timeout=30,
            )
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return [out_path]
        except Exception:
            pass
    return frames


def _normalize_image_assets(source_path: Path, output_dir: Path) -> list[PageAsset]:
    frames = decode_image_frames(source_path, output_dir)
    if not frames:
        raise ValueError(f"No se pudo decodificar la imagen '{source_path.name}'.")
    assets: list[PageAsset] = []
    for idx, frame_path in enumerate(frames, start=1):
        width = height = 0
        try:
            with Image.open(frame_path) as im:
                width, height = im.size
        except Exception:
            pass
        assets.append(
            PageAsset(
                page_number=idx,
                image_path=frame_path,
                mime_type="image/png",
                width=width,
                height=height,
                text_hint="",
                has_vector_graphics=False,
                has_embedded_images=True,
                source_path=source_path,
            )
        )
    return assets


class ImageIngestor(BaseIngestor):
    """Ingestor for standalone images and multi-page TIFFs (PNG/JPG/WEBP/TIFF/BMP/GIF/ICO/HEIC/AVIF)."""

    source_type = "image"
    supported_extensions = tuple(sorted(IMAGE_EXTENSIONS))

    def count_pages(self, source_path: Path) -> int:
        if source_path.suffix.lower() in {".tif", ".tiff"}:
            try:
                with Image.open(source_path) as img:
                    return max(1, int(getattr(img, "n_frames", 1)))
            except Exception:
                return 1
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
        assets = await asyncio.to_thread(_normalize_image_assets, source_path, output_dir)
        for asset in assets:
            yield asset
