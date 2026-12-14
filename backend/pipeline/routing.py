from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import pymupdf
from PIL import Image, ImageFilter, ImageOps

from backend.local_engine import (
    GIF_EXTENSIONS,
    IMAGE_EXTENSIONS,
    MARKDOWN_EXTENSIONS,
    PDF_EXTENSIONS,
    PYMUPDF_DOC_EXTENSIONS,
    SHEET_OFFICE_EXTENSIONS,
    SLIDE_OFFICE_EXTENSIONS,
    VECTOR_MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    WORD_OFFICE_EXTENSIONS,
    classify_file,
    explain_skip_reason,
)

# ── Tier & Complexity Thresholds ──────────────────────────────────────────────

HD_IMAGE_MIN_LONG_SIDE = 1280
HD_IMAGE_MIN_PIXELS = 900_000  # ~1280x720 HD

WORD_PROMOTE_MEDIUM_MB = 8.0
WORD_PROMOTE_HIGH_MB = 20.0
WORD_PROMOTE_MEDIUM_HD_IMAGES = 3
WORD_PROMOTE_HIGH_HD_IMAGES = 6

PDF_PPT_PROMOTE_HIGH_MB = 15.0
PDF_PPT_PROMOTE_HIGH_HD_IMAGES = 5

BLUR_VAR_THRESHOLD = 8.0
BLUR_EDGE_P99_THRESHOLD = 12.0
MIN_CONTRAST_STD = 2.5
MIN_IMAGE_DIM = 24


class ModelTier(str, Enum):
    """Execution model tier selected dynamically per file type & visual complexity."""

    BEST_CNN = "best_cnn"  # Images, SVG, or heavy/HD-rich promoted docs (best CNN / high model)
    MEDIUM = "medium"      # PDFs, Presentations, or moderately heavy Word docs
    SMALL = "small"        # Standard lightweight Word docs, spreadsheets, text/code


TIER_LABELS: dict[ModelTier, str] = {
    ModelTier.BEST_CNN: "Mejor CNN (Alto)",
    ModelTier.MEDIUM: "Modelo Medio",
    ModelTier.SMALL: "Modelo Pequeño",
}


@dataclass(slots=True)
class ImageQualityReport:
    is_acceptable: bool
    width: int
    height: int
    sharpness_var: float
    edge_p99: float
    contrast_std: float
    reason: str | None = None


@dataclass(slots=True)
class DocumentComplexity:
    size_bytes: int
    size_mb: float
    embedded_images: int = 0
    hd_images: int = 0


@dataclass(slots=True)
class RoutingDecision:
    should_skip: bool
    skip_reason: str | None
    tier: ModelTier
    tier_label: str
    promoted: bool
    recommended_dpi: int
    routing_reason: str
    complexity: DocumentComplexity
    image_quality: ImageQualityReport | None = None


# ── Image Sharpness / Blur Detector ("multimedia muy borroso") ────────────────


def _compute_laplacian_metrics(gray_img: Image.Image) -> tuple[float, float, float]:
    """Return (laplacian_variance, edge_p99, contrast_std) quickly on normalized grayscale."""
    w, h = gray_img.size
    if max(w, h) > 1024:
        scale = 1024.0 / float(max(w, h))
        gray_img = gray_img.resize(
            (max(1, int(w * scale)), max(1, int(h * scale))),
            Image.Resampling.BILINEAR,
        )

    try:
        import numpy as np

        arr = np.asarray(gray_img, dtype=np.float32)
        if arr.shape[0] < 3 or arr.shape[1] < 3:
            return 0.0, 0.0, float(np.std(arr))
        lap = (
            arr[:-2, 1:-1]
            + arr[2:, 1:-1]
            + arr[1:-1, :-2]
            + arr[1:-1, 2:]
            - 4.0 * arr[1:-1, 1:-1]
        )
        return (
            round(float(np.var(lap)), 2),
            round(float(np.percentile(np.abs(lap), 99)), 2),
            round(float(np.std(arr)), 2),
        )
    except Exception:
        # Pure-Pillow fallback if numpy is ever unavailable
        kernel = ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)
        filtered = gray_img.filter(kernel)
        px = list(filtered.tobytes())
        if not px:
            return 0.0, 0.0, 0.0
        centered = [p - 128.0 for p in px]
        mean = sum(centered) / len(centered)
        var = sum((v - mean) ** 2 for v in centered) / len(centered)
        abs_sorted = sorted(abs(v) for v in centered)
        p99 = abs_sorted[int(0.99 * (len(abs_sorted) - 1))]
        gpx = list(gray_img.tobytes())
        gmean = sum(gpx) / len(gpx)
        gstd = (sum((v - gmean) ** 2 for v in gpx) / len(gpx)) ** 0.5
        return round(var, 2), round(p99, 2), round(gstd, 2)


def inspect_image_quality(image_path: Path) -> ImageQualityReport:
    """Detect unreadable, blank, or severely blurry images before OCR/Vision conversion."""
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            if w < MIN_IMAGE_DIM or h < MIN_IMAGE_DIM:
                return ImageQualityReport(
                    is_acceptable=False,
                    width=w,
                    height=h,
                    sharpness_var=0.0,
                    edge_p99=0.0,
                    contrast_std=0.0,
                    reason=(
                        f"Imagen demasiado pequeña/ilegible ({w}×{h}px): "
                        "omitida para evitar Markdown vacío o erróneo."
                    ),
                )
            gray = img.convert("L")
            var, p99, std = _compute_laplacian_metrics(gray)
    except Exception:
        # If Pillow cannot open directly (e.g. HEIC/AVIF decoded via ffmpeg later), let pipeline handle it
        return ImageQualityReport(
            is_acceptable=True,
            width=0,
            height=0,
            sharpness_var=100.0,
            edge_p99=100.0,
            contrast_std=50.0,
        )

    if std < MIN_CONTRAST_STD:
        return ImageQualityReport(
            is_acceptable=False,
            width=w,
            height=h,
            sharpness_var=var,
            edge_p99=p99,
            contrast_std=std,
            reason=(
                f"Imagen vacía o sin contraste legible (contraste={std:.1f}): "
                "omitida, no se convirtió a .md."
            ),
        )

    if var < BLUR_VAR_THRESHOLD and p99 < BLUR_EDGE_P99_THRESHOLD:
        return ImageQualityReport(
            is_acceptable=False,
            width=w,
            height=h,
            sharpness_var=var,
            edge_p99=p99,
            contrast_std=std,
            reason=(
                f"Imagen muy borrosa o desenfocada (nitidez={var:.2f}, bordes={p99:.1f}): "
                "omitida, no se convirtió a .md."
            ),
        )

    return ImageQualityReport(
        is_acceptable=True,
        width=w,
        height=h,
        sharpness_var=var,
        edge_p99=p99,
        contrast_std=std,
    )


def enhance_image_for_cnn(image_path: Path, output_path: Path) -> Path:
    """Prepare an image for best-CNN OCR/Vision without degrading sharp native text pixels.

    Applies EXIF orientation and RGB normalization; applies gentle zero-clipping autocontrast
    only when the image has low contrast (e.g. washed-out photos/scans).
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(image_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in {"RGB", "L"}:
            img = img.convert("RGB")
        gray = img.convert("L")
        _var, _p99, contrast_std = _compute_laplacian_metrics(gray)
        # Only stretch contrast on genuinely washed-out/dim photos (preserve crisp scans as-is)
        if 4.0 <= contrast_std < 28.0:
            img = ImageOps.autocontrast(img, cutoff=0)
        img.save(output_path, format="PNG")
    return output_path


# ── Fast Document Complexity Inspector (MB + Embedded HD Images) ──────────────


def _is_hd_dimensions(w: int, h: int) -> bool:
    return max(w, h) >= HD_IMAGE_MIN_LONG_SIDE or (w * h) >= HD_IMAGE_MIN_PIXELS


def _inspect_zip_media_images(source_path: Path, prefixes: tuple[str, ...]) -> tuple[int, int]:
    """Count total & HD embedded images inside OOXML/ODF packages (.docx/.pptx/.xlsx/.odt/.odp/.ods)."""
    total = 0
    hd = 0
    try:
        with zipfile.ZipFile(source_path, "r") as zf:
            for info in zf.infolist():
                low = info.filename.lower()
                if not any(low.startswith(pref) for pref in prefixes):
                    continue
                if info.is_dir() or info.file_size <= 0:
                    continue
                total += 1
                try:
                    blob = zf.read(info.filename)
                    with Image.open(io.BytesIO(blob)) as im:
                        w, h = im.size
                    if _is_hd_dimensions(w, h):
                        hd += 1
                except Exception:
                    # Large raster media blob (>400 KB) is likely HD even if Pillow cannot parse EMF/WMF
                    if info.file_size >= 400 * 1024:
                        hd += 1
    except Exception:
        pass
    return total, hd


def _inspect_pdf_images(source_path: Path, *, max_pages: int = 40) -> tuple[int, int]:
    """Count unique embedded images and HD images in a PDF quickly via PyMuPDF metadata."""
    seen_xrefs: set[int] = set()
    total = 0
    hd = 0
    try:
        with pymupdf.open(source_path) as doc:
            pages_to_check = min(doc.page_count, max_pages)
            for idx in range(pages_to_check):
                page = doc.load_page(idx)
                for img_info in page.get_images(full=True):
                    xref = int(img_info[0])
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)
                    w = int(img_info[2]) if len(img_info) > 2 else 0
                    h = int(img_info[3]) if len(img_info) > 3 else 0
                    total += 1
                    if _is_hd_dimensions(w, h):
                        hd += 1
    except Exception:
        pass
    return total, hd


def inspect_document_complexity(source_path: Path) -> DocumentComplexity:
    size_bytes = source_path.stat().st_size if source_path.exists() else 0
    size_mb = round(size_bytes / (1024.0 * 1024.0), 2)
    ext = source_path.suffix.lower()

    embedded = 0
    hd = 0
    if source_path.exists():
        if ext in {".docx", ".docm", ".dotx"}:
            embedded, hd = _inspect_zip_media_images(source_path, ("word/media/",))
        elif ext in {".pptx", ".pptm", ".ppsx", ".potx"}:
            embedded, hd = _inspect_zip_media_images(source_path, ("ppt/media/",))
        elif ext in {".xlsx", ".xlsm", ".xltx"}:
            embedded, hd = _inspect_zip_media_images(source_path, ("xl/media/",))
        elif ext in {".odt", ".odp", ".ods"}:
            embedded, hd = _inspect_zip_media_images(source_path, ("pictures/",))
        elif ext in PDF_EXTENSIONS:
            embedded, hd = _inspect_pdf_images(source_path)

    return DocumentComplexity(
        size_bytes=size_bytes,
        size_mb=size_mb,
        embedded_images=embedded,
        hd_images=hd,
    )


# ── Main File Router ──────────────────────────────────────────────────────────


def analyze_file_routing(
    source_path: Path,
    *,
    check_image_blur: bool = True,
) -> RoutingDecision:
    """Decide skip vs convert and assign the optimal ModelTier based on file type, size, HD images & blur.

    Policy:
    - GIFs (.gif), Videos (.mp4/.mkv/...), and very blurry/unreadable images -> SKIPPED with warning reason.
    - Images & SVG -> BEST_CNN (best convolutional neural network / highest accuracy model).
    - PDFs & Presentations -> MEDIUM (promoted to BEST_CNN if heavy in MB or many HD images).
    - Word documents -> SMALL (promoted automatically to MEDIUM or BEST_CNN if heavy in MB or many HD images).
    - Spreadsheets / Text / Code -> SMALL (promoted if heavy/HD-rich).
    """
    ext = source_path.suffix.lower()
    size_bytes = source_path.stat().st_size if source_path.exists() else 0
    base_complexity = DocumentComplexity(
        size_bytes=size_bytes,
        size_mb=round(size_bytes / (1024.0 * 1024.0), 2),
    )

    # 1. Explicitly excluded multimedia: GIFs & Videos are NOT converted to .md
    if ext in GIF_EXTENSIONS:
        return RoutingDecision(
            should_skip=True,
            skip_reason="GIF omitido (.gif): las animaciones GIF no se convierten a Markdown.",
            tier=ModelTier.SMALL,
            tier_label=TIER_LABELS[ModelTier.SMALL],
            promoted=False,
            recommended_dpi=130,
            routing_reason="GIF excluido de conversión a .md.",
            complexity=base_complexity,
        )

    if ext in VIDEO_EXTENSIONS:
        return RoutingDecision(
            should_skip=True,
            skip_reason=f"Video omitido ({ext}): los archivos de video no se convierten a Markdown.",
            tier=ModelTier.SMALL,
            tier_label=TIER_LABELS[ModelTier.SMALL],
            promoted=False,
            recommended_dpi=130,
            routing_reason="Video excluido de conversión a .md.",
            complexity=base_complexity,
        )

    category = classify_file(source_path)
    if category == "other":
        return RoutingDecision(
            should_skip=True,
            skip_reason=explain_skip_reason(source_path),
            tier=ModelTier.SMALL,
            tier_label=TIER_LABELS[ModelTier.SMALL],
            promoted=False,
            recommended_dpi=130,
            routing_reason="Formato no soportado.",
            complexity=base_complexity,
        )

    # 2. Existing Markdown passthrough
    if ext in MARKDOWN_EXTENSIONS:
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.SMALL,
            tier_label="MD Intacto",
            promoted=False,
            recommended_dpi=130,
            routing_reason="Archivo Markdown original conservado sin cambios.",
            complexity=base_complexity,
        )

    # 3. Standalone Images -> Blur quality check + BEST_CNN tier
    if ext in IMAGE_EXTENSIONS:
        quality = inspect_image_quality(source_path) if (check_image_blur and source_path.exists()) else None
        if quality is not None and not quality.is_acceptable:
            return RoutingDecision(
                should_skip=True,
                skip_reason=quality.reason or "Imagen muy borrosa o ilegible: omitida.",
                tier=ModelTier.BEST_CNN,
                tier_label=TIER_LABELS[ModelTier.BEST_CNN],
                promoted=False,
                recommended_dpi=220,
                routing_reason="Descartada por control de nitidez/calidad visual.",
                complexity=base_complexity,
                image_quality=quality,
            )
        sharp_note = (
            f" (nitidez={quality.sharpness_var:.1f})" if quality is not None and quality.width > 0 else ""
        )
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.BEST_CNN,
            tier_label=TIER_LABELS[ModelTier.BEST_CNN],
            promoted=False,
            recommended_dpi=220,
            routing_reason=f"Imagen → Mejor red neuronal convolucional (CNN){sharp_note}.",
            complexity=base_complexity,
            image_quality=quality,
        )

    # 4. Vector SVG -> BEST_CNN tier
    if ext in VECTOR_MEDIA_EXTENSIONS:
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.BEST_CNN,
            tier_label=TIER_LABELS[ModelTier.BEST_CNN],
            promoted=False,
            recommended_dpi=200,
            routing_reason="Gráfico vectorial SVG → Mejor CNN (Alto).",
            complexity=base_complexity,
        )

    # 5. Inspect complexity (MB + embedded HD images) for PDFs, Presentations, Word, Spreadsheets
    complexity = inspect_document_complexity(source_path) if source_path.exists() else base_complexity

    # 5a. PDFs & eBooks -> MEDIUM by default; promote to BEST_CNN if heavy or HD-rich
    if ext in PDF_EXTENSIONS | PYMUPDF_DOC_EXTENSIONS:
        if complexity.size_mb >= PDF_PPT_PROMOTE_HIGH_MB or complexity.hd_images >= PDF_PPT_PROMOTE_HIGH_HD_IMAGES:
            return RoutingDecision(
                should_skip=False,
                skip_reason=None,
                tier=ModelTier.BEST_CNN,
                tier_label=TIER_LABELS[ModelTier.BEST_CNN],
                promoted=True,
                recommended_dpi=200,
                routing_reason=(
                    f"PDF promovido a Mejor CNN (Alto): {complexity.size_mb:.1f} MB, "
                    f"{complexity.hd_images} imagen(es) HD."
                ),
                complexity=complexity,
            )
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.MEDIUM,
            tier_label=TIER_LABELS[ModelTier.MEDIUM],
            promoted=False,
            recommended_dpi=160,
            routing_reason=f"PDF → Modelo Medio ({complexity.size_mb:.2f} MB, {complexity.hd_images} img HD).",
            complexity=complexity,
        )

    # 5b. Presentations (.ppt/.pptx/.odp) -> MEDIUM by default; promote to BEST_CNN if heavy or HD-rich
    if ext in SLIDE_OFFICE_EXTENSIONS:
        if complexity.size_mb >= PDF_PPT_PROMOTE_HIGH_MB or complexity.hd_images >= PDF_PPT_PROMOTE_HIGH_HD_IMAGES:
            return RoutingDecision(
                should_skip=False,
                skip_reason=None,
                tier=ModelTier.BEST_CNN,
                tier_label=TIER_LABELS[ModelTier.BEST_CNN],
                promoted=True,
                recommended_dpi=200,
                routing_reason=(
                    f"Presentación promovida a Mejor CNN (Alto): {complexity.size_mb:.1f} MB, "
                    f"{complexity.hd_images} imagen(es) HD."
                ),
                complexity=complexity,
            )
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.MEDIUM,
            tier_label=TIER_LABELS[ModelTier.MEDIUM],
            promoted=False,
            recommended_dpi=160,
            routing_reason=(
                f"Presentación → Modelo Medio ({complexity.size_mb:.2f} MB, {complexity.hd_images} img HD)."
            ),
            complexity=complexity,
        )

    # 5c. Word documents (.doc/.docx/.odt/.rtf) -> SMALL by default;
    #     auto-promote clearly when heavy in MB or containing many HD images!
    if ext in WORD_OFFICE_EXTENSIONS:
        if complexity.size_mb >= WORD_PROMOTE_HIGH_MB or complexity.hd_images >= WORD_PROMOTE_HIGH_HD_IMAGES:
            return RoutingDecision(
                should_skip=False,
                skip_reason=None,
                tier=ModelTier.BEST_CNN,
                tier_label=TIER_LABELS[ModelTier.BEST_CNN],
                promoted=True,
                recommended_dpi=200,
                routing_reason=(
                    f"Word promovido a Mejor CNN (Alto): pesa {complexity.size_mb:.1f} MB y contiene "
                    f"{complexity.hd_images} imagen(es) HD."
                ),
                complexity=complexity,
            )
        if complexity.size_mb >= WORD_PROMOTE_MEDIUM_MB or complexity.hd_images >= WORD_PROMOTE_MEDIUM_HD_IMAGES:
            return RoutingDecision(
                should_skip=False,
                skip_reason=None,
                tier=ModelTier.MEDIUM,
                tier_label=TIER_LABELS[ModelTier.MEDIUM],
                promoted=True,
                recommended_dpi=160,
                routing_reason=(
                    f"Word promovido a Modelo Medio: pesa {complexity.size_mb:.1f} MB y contiene "
                    f"{complexity.hd_images} imagen(es) HD."
                ),
                complexity=complexity,
            )
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.SMALL,
            tier_label=TIER_LABELS[ModelTier.SMALL],
            promoted=False,
            recommended_dpi=130,
            routing_reason=(
                f"Word ligero ({complexity.size_mb:.2f} MB, {complexity.hd_images} img HD) → Modelo Pequeño."
            ),
            complexity=complexity,
        )

    # 5d. Spreadsheets (.xls/.xlsx/.xlsm/.ods) -> SMALL (promote if heavy/HD-rich)
    if ext in SHEET_OFFICE_EXTENSIONS:
        if complexity.size_mb >= WORD_PROMOTE_MEDIUM_MB or complexity.hd_images >= WORD_PROMOTE_MEDIUM_HD_IMAGES:
            return RoutingDecision(
                should_skip=False,
                skip_reason=None,
                tier=ModelTier.MEDIUM,
                tier_label=TIER_LABELS[ModelTier.MEDIUM],
                promoted=True,
                recommended_dpi=160,
                routing_reason=(
                    f"Excel promovido a Modelo Medio: {complexity.size_mb:.1f} MB, {complexity.hd_images} img HD."
                ),
                complexity=complexity,
            )
        return RoutingDecision(
            should_skip=False,
            skip_reason=None,
            tier=ModelTier.SMALL,
            tier_label=TIER_LABELS[ModelTier.SMALL],
            promoted=False,
            recommended_dpi=130,
            routing_reason=f"Excel → Modelo Pequeño ({complexity.size_mb:.2f} MB).",
            complexity=complexity,
        )

    # 6. Text / Code / HTML / CSV / Audio metadata -> SMALL
    return RoutingDecision(
        should_skip=False,
        skip_reason=None,
        tier=ModelTier.SMALL,
        tier_label=TIER_LABELS[ModelTier.SMALL],
        promoted=False,
        recommended_dpi=130,
        routing_reason=f"Documento ligero ({ext}) → Modelo Pequeño.",
        complexity=complexity,
    )


def infer_provider_tier(model_name: str, kind: str = "") -> ModelTier:
    """Classify an AI provider's configured model name into BEST_CNN / MEDIUM / SMALL for smart pool routing."""
    m = (model_name or "").strip().lower()
    k = (kind or "").strip().lower()
    if k == "local":
        return ModelTier.BEST_CNN

    tokens = set(re.split(r"[^a-z0-9]+", m))

    # Explicit small / lite / nano / fast-mini models (token-matched so 'gemini' never matches 'mini')
    if ("lite" in tokens or "nano" in tokens or "haiku" in tokens or "small" in tokens or "3b" in tokens or "4b" in tokens or "8b" in tokens) or (
        "mini" in tokens and "4o" not in tokens
    ):
        return ModelTier.SMALL

    # Explicit high-capacity / pro / flagship vision models
    high_tokens = {"pro", "sonnet", "opus", "maverick", "72b", "90b", "4o"}
    if (tokens & high_tokens) and "mini" not in tokens and "nano" not in tokens:
        return ModelTier.BEST_CNN
    if "gpt-5" in m and "mini" not in tokens and "nano" not in tokens:
        return ModelTier.BEST_CNN

    # Default balanced models (gemini-flash-latest, gpt-4o-mini, scout, qwen2.5vl:7b, mock)
    return ModelTier.MEDIUM
