from __future__ import annotations

import csv
import gzip
import io
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pymupdf
from PIL import Image, ImageOps

# ── Supported file categories ──────────────────────────────────────────────────

MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})
PDF_EXTENSIONS = frozenset({".pdf"})
PYMUPDF_DOC_EXTENSIONS = frozenset({".xps", ".oxps", ".epub", ".fb2", ".cbz"})
GIF_EXTENSIONS = frozenset({".gif"})
IMAGE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".jfif",
        ".webp",
        ".bmp",
        ".tiff",
        ".tif",
        ".ico",
        ".ppm",
        ".pgm",
        ".pbm",
        ".heic",
        ".heif",
        ".avif",
    }
)
WORD_OFFICE_EXTENSIONS = frozenset({".doc", ".docx", ".dot", ".dotx", ".docm", ".odt", ".rtf"})
SLIDE_OFFICE_EXTENSIONS = frozenset({".ppt", ".pptx", ".pps", ".ppsx", ".pot", ".potx", ".pptm", ".odp"})
SHEET_OFFICE_EXTENSIONS = frozenset({".xls", ".xlsx", ".xlsm", ".xlsb", ".xlt", ".xltx", ".ods"})
OFFICE_DOC_EXTENSIONS = WORD_OFFICE_EXTENSIONS | SLIDE_OFFICE_EXTENSIONS | SHEET_OFFICE_EXTENSIONS
CODE_DOC_EXTENSIONS = frozenset(
    {
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".jsx",
        ".tsx",
        ".java",
        ".kt",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".go",
        ".rs",
        ".rb",
        ".php",
        ".sh",
        ".bash",
        ".bat",
        ".cmd",
        ".ps1",
        ".css",
        ".scss",
        ".less",
        ".sql",
        ".vue",
        ".svelte",
    }
)
TEXT_DOC_EXTENSIONS = (
    frozenset(
        {
            ".txt",
            ".csv",
            ".tsv",
            ".html",
            ".htm",
            ".xhtml",
            ".json",
            ".jsonl",
            ".xml",
            ".yaml",
            ".yml",
            ".toml",
            ".ini",
            ".cfg",
            ".conf",
            ".properties",
            ".rst",
            ".log",
            ".tex",
            ".bib",
            ".adoc",
            ".org",
            ".mdx",
        }
    )
    | CODE_DOC_EXTENSIONS
)
DOC_EXTENSIONS = OFFICE_DOC_EXTENSIONS | TEXT_DOC_EXTENSIONS | PYMUPDF_DOC_EXTENSIONS
AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".wma", ".opus", ".aiff", ".aif", ".amr", ".mid", ".midi"}
)
VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".wmv", ".mpeg", ".mpg", ".flv", ".3gp", ".m2ts", ".mts"}
)
VECTOR_MEDIA_EXTENSIONS = frozenset({".svg", ".svgz"})
MULTIMEDIA_EXTENSIONS = AUDIO_EXTENSIONS | VECTOR_MEDIA_EXTENSIONS
EXCLUDED_MULTIMEDIA_EXTENSIONS = GIF_EXTENSIONS | VIDEO_EXTENSIONS

# Formats rendered FIRST to page PNG images and THEN converted from images to Markdown
VISUAL_DOCUMENT_EXTENSIONS = OFFICE_DOC_EXTENSIONS | PYMUPDF_DOC_EXTENSIONS | VECTOR_MEDIA_EXTENSIONS
VISUAL_PIPELINE_EXTENSIONS = (
    PDF_EXTENSIONS | IMAGE_EXTENSIONS | VISUAL_DOCUMENT_EXTENSIONS
)

ALL_SCAN_EXTENSIONS = (
    MARKDOWN_EXTENSIONS
    | PDF_EXTENSIONS
    | IMAGE_EXTENSIONS
    | DOC_EXTENSIONS
    | MULTIMEDIA_EXTENSIONS
)

_SKIP_CATEGORY_HINTS: dict[str, tuple[frozenset[str], str]] = {
    "gif": (
        GIF_EXTENSIONS,
        "GIF omitido ({ext}): las animaciones GIF no se convierten a Markdown.",
    ),
    "video": (
        VIDEO_EXTENSIONS,
        "Video omitido ({ext}): los archivos de video no se convierten a Markdown.",
    ),
    "archive": (
        frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".cab"}),
        "Archivo comprimido ({ext}): descomprímelo si deseas convertir los documentos internos.",
    ),
    "binary": (
        frozenset({".exe", ".msi", ".dll", ".so", ".dylib", ".bin", ".iso", ".img", ".dmg", ".apk", ".jar", ".pyc", ".class", ".o", ".obj"}),
        "Archivo binario o ejecutable ({ext}): no contiene un documento convertible a Markdown.",
    ),
    "database": (
        frozenset({".db", ".sqlite", ".sqlite3", ".mdb", ".accdb", ".bak", ".dmp"}),
        "Base de datos binaria ({ext}): formato no convertible directamente a Markdown.",
    ),
    "font": (
        frozenset({".ttf", ".otf", ".woff", ".woff2", ".eot"}),
        "Fuente tipográfica ({ext}): recurso de sistema no convertible a Markdown.",
    ),
    "design": (
        frozenset({".psd", ".ai", ".indd", ".dwg", ".dxf", ".blend", ".fbx", ".stl", ".3ds", ".fig", ".sketch"}),
        "Archivo de diseño/CAD propietario ({ext}): requiere exportarse primero a PDF o imagen.",
    ),
    "shortcut": (
        frozenset({".lnk", ".url", ".desktop"}),
        "Acceso directo del sistema ({ext}): no es un archivo de contenido.",
    ),
}


def explain_skip_reason(path: Path) -> str:
    """Return a concise Spanish summary explaining why a file is not converted."""
    ext = path.suffix.lower()
    if not ext:
        return "Archivo sin extensión reconocible: omitido por seguridad."
    for _group, (exts, template) in _SKIP_CATEGORY_HINTS.items():
        if ext in exts:
            return template.format(ext=ext)
    return f"Formato '{ext}' no soportado para conversión a Markdown."


def classify_file(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in MARKDOWN_EXTENSIONS:
        return "markdown"
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in DOC_EXTENSIONS:
        return "doc"
    if ext in MULTIMEDIA_EXTENSIONS:
        return "multimedia"
    return "other"


def find_libreoffice_path() -> str | None:
    for candidate in ("soffice", "libreoffice"):
        found = shutil.which(candidate)
        if found:
            return found
    if platform.system().lower() == "windows":
        for p in (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        ):
            if Path(p).exists():
                return p
    return None


def detect_ms_office_apps() -> dict[str, bool]:
    if platform.system().lower() != "windows":
        return {"word": False, "powerpoint": False, "excel": False}
    roots = [
        Path(r"C:\Program Files\Microsoft Office\root\Office16"),
        Path(r"C:\Program Files (x86)\Microsoft Office\root\Office16"),
        Path(r"C:\Program Files\Microsoft Office\Office16"),
        Path(r"C:\Program Files (x86)\Microsoft Office\Office16"),
        Path(r"C:\Program Files\Microsoft Office\Office15"),
    ]
    found = {"word": False, "powerpoint": False, "excel": False}
    for root in roots:
        if (root / "WINWORD.EXE").exists():
            found["word"] = True
        if (root / "POWERPNT.EXE").exists():
            found["powerpoint"] = True
        if (root / "EXCEL.EXE").exists():
            found["excel"] = True
    return found


def find_ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def detect_local_capabilities() -> dict[str, bool]:
    """Report which local PC processing libraries and visual renderers are installed."""

    def _has(module_name: str) -> bool:
        try:
            __import__(module_name)
            return True
        except Exception:
            return False

    office_apps = detect_ms_office_apps()
    return {
        "pymupdf": True,
        "pymupdf4llm": _has("pymupdf4llm"),
        "rapidocr": _has("rapidocr_onnxruntime"),
        "windows_ocr": platform.system().lower() == "windows",
        "python_docx": _has("docx"),
        "python_pptx": _has("pptx"),
        "openpyxl": _has("openpyxl"),
        "markdownify": _has("markdownify"),
        "mutagen": _has("mutagen"),
        "pillow": True,
        "libreoffice": find_libreoffice_path() is not None,
        "ms_office": any(office_apps.values()),
        "ffmpeg": find_ffmpeg_path() is not None,
    }


# ── Local OCR Engine (RapidOCR ONNX + Windows OCR fallback) ───────────────────


class LocalOCREngine:
    """Thread-safe local CPU OCR engine using RapidOCR ONNX with Windows OCR fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rapid_ocr: Any = None
        self._rapid_init_failed = False

    def _get_rapid_ocr(self) -> Any | None:
        if self._rapid_init_failed:
            return None
        if self._rapid_ocr is not None:
            return self._rapid_ocr
        with self._lock:
            if self._rapid_ocr is not None:
                return self._rapid_ocr
            try:
                from rapidocr_onnxruntime import RapidOCR

                self._rapid_ocr = RapidOCR()
                return self._rapid_ocr
            except Exception:
                self._rapid_init_failed = True
                return None

    def extract_text(self, image_path: Path, *, enhance_cnn: bool = False) -> tuple[str, str]:
        """Return (extracted_text, engine_name). Runs 100% locally on CPU using CNN (PP-OCRv4)."""
        if not image_path.exists():
            return "", "none"

        target_path = image_path
        tmp_enhanced: Path | None = None
        if enhance_cnn:
            try:
                from backend.pipeline.routing import enhance_image_for_cnn

                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp_enhanced = Path(tmp.name)
                enhance_image_for_cnn(image_path, tmp_enhanced)
                target_path = tmp_enhanced
            except Exception:
                tmp_enhanced = None
                target_path = image_path

        try:
            # 1. Primary: RapidOCR ONNX (PP-OCRv4 CNN — convolutional detection & recognition)
            ocr = self._get_rapid_ocr()
            if ocr is not None:
                try:
                    with self._lock:
                        result, _ = ocr(str(target_path))
                    text = self._format_rapidocr_result(result)
                    label = "RapidOCR PP-OCRv4 (Mejor CNN)" if enhance_cnn else "RapidOCR CNN (Local)"
                    return text, label
                except Exception:
                    pass

            # 2. Fallback: Built-in Windows 10/11 OCR via WinRT (zero extra binaries)
            if platform.system().lower() == "windows":
                win_text = self._run_windows_ocr(target_path)
                if win_text:
                    return win_text, "Windows OCR (Local)"

            return "", "local-no-ocr"
        finally:
            if tmp_enhanced is not None:
                tmp_enhanced.unlink(missing_ok=True)

    @staticmethod
    def _format_rapidocr_result(result: Any) -> str:
        if not result:
            return ""

        items: list[tuple[float, float, float, str]] = []
        for entry in result:
            if not entry or len(entry) < 2:
                continue
            box = entry[0]
            text = str(entry[1]).strip()
            if not text:
                continue
            try:
                xs = [float(pt[0]) for pt in box]
                ys = [float(pt[1]) for pt in box]
                y_mid = (min(ys) + max(ys)) / 2.0
                height = max(8.0, max(ys) - min(ys))
                x_left = min(xs)
            except Exception:
                y_mid, height, x_left = 0.0, 12.0, 0.0
            items.append((y_mid, x_left, height, text))

        if not items:
            return ""

        # Sort top-to-bottom, then group tokens on the same visual line
        items.sort(key=lambda t: (t[0], t[1]))
        lines: list[list[tuple[float, float, float, str]]] = []
        for item in items:
            y_mid, _x_left, height, _text = item
            if not lines:
                lines.append([item])
                continue
            prev_line = lines[-1]
            prev_y = sum(x[0] for x in prev_line) / len(prev_line)
            prev_h = max(x[2] for x in prev_line)
            tolerance = max(height, prev_h) * 0.6
            if abs(y_mid - prev_y) <= tolerance:
                prev_line.append(item)
            else:
                lines.append([item])

        rendered_lines: list[str] = []
        for line in lines:
            line.sort(key=lambda t: t[1])
            rendered_lines.append(" ".join(t[3] for t in line).strip())
        return "\n".join(l for l in rendered_lines if l).strip()

    @staticmethod
    def _run_windows_ocr(image_path: Path) -> str:
        escaped_path = str(image_path.resolve()).replace("'", "''")
        ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
}})[0]

function Await($winRtTask, $resultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($resultType)
    $netTask = $asTask.Invoke($null, @($winRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{escaped_path}')) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {{
    $lang = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Select-Object -First 1
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
}}
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
($result.Lines | ForEach-Object {{ $_.Text }}) -join "`n"
"""
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return ""


_DEFAULT_OCR_ENGINE = LocalOCREngine()


def get_default_ocr_engine() -> LocalOCREngine:
    return _DEFAULT_OCR_ENGINE


# ── Local ASCII Preview Helper ─────────────────────────────────────────────────

_ASCII_RAMP = " .:-=+*#%@"


def image_to_ascii(image_path: Path, *, width: int = 64, max_height: int = 24) -> str:
    """Render a compact, readable grayscale ASCII art representation of an image."""
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img).convert("L")
            orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0:
                return ""
            target_w = max(24, min(width, orig_w))
            aspect = orig_h / float(orig_w)
            target_h = max(8, min(max_height, int(target_w * aspect * 0.48)))
            resized = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
            pixels = list(resized.tobytes())
            ramp_len = len(_ASCII_RAMP) - 1
            rows: list[str] = []
            for r in range(target_h):
                row_slice = pixels[r * target_w : (r + 1) * target_w]
                # Invert luminance so dark strokes appear dense on dark terminals/UIs
                chars = [_ASCII_RAMP[int(((255 - px) / 255.0) * ramp_len)] for px in row_slice]
                rows.append("".join(chars).rstrip())
            # Trim fully blank top/bottom rows
            while rows and not rows[0].strip():
                rows.pop(0)
            while rows and not rows[-1].strip():
                rows.pop()
            return "\n".join(rows)
    except Exception:
        return ""


# ── PDF & Image Local Markdown Extractors ──────────────────────────────────────


def _normalize_whitespace(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_pdf_page_text_pymupdf(pdf_path: Path, page_number: int) -> tuple[str, bool, bool]:
    """Return (markdown_text, has_images, has_drawings) for a single 1-indexed PDF page."""
    has_images = False
    has_drawings = False
    with pymupdf.open(pdf_path) as doc:
        page = doc.load_page(page_number - 1)
        has_images = len(page.get_images(full=False)) > 0
        has_drawings = len(page.get_drawings()) > 0
        plain_fallback = (page.get_text("text") or "").strip()

    md_text = ""
    try:
        import pymupdf4llm

        md_text = pymupdf4llm.to_markdown(
            str(pdf_path),
            pages=[page_number - 1],
            show_progress=False,
        )
        md_text = _normalize_whitespace(md_text)
    except Exception:
        md_text = _normalize_whitespace(plain_fallback)

    if not md_text and plain_fallback:
        md_text = _normalize_whitespace(plain_fallback)

    return md_text, has_images, has_drawings


def extract_pdf_page_local_markdown(
    pdf_path: Path,
    page_number: int,
    image_path: Path | None = None,
    *,
    enable_ocr: bool = True,
    include_ascii: bool = False,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    """Convert one PDF page locally using PyMuPDF4LLM + optional RapidOCR/WinOCR."""
    ocr = ocr_engine or get_default_ocr_engine()
    md_text, has_images, has_drawings = _extract_pdf_page_text_pymupdf(pdf_path, page_number)
    used_parts: list[str] = ["PyMuPDF4LLM"]

    alnum_count = sum(1 for ch in md_text if ch.isalnum())
    needs_ocr = enable_ocr and image_path is not None and image_path.exists() and (
        alnum_count < 40 or has_images
    )

    ocr_text = ""
    if needs_ocr and image_path is not None:
        ocr_text, ocr_label = ocr.extract_text(image_path)
        if ocr_text:
            used_parts.append(ocr_label)

    sections: list[str] = []
    if alnum_count < 40 and ocr_text:
        # Scanned PDF page: OCR is the primary content
        sections.append(ocr_text)
    else:
        if md_text:
            sections.append(md_text)
        # If page also had images with meaningful new OCR text not already in native text
        if ocr_text and alnum_count >= 40:
            native_lower = re.sub(r"\s+", " ", md_text.lower())
            novel_lines = [
                ln
                for ln in ocr_text.splitlines()
                if len(ln.strip()) >= 4 and ln.strip().lower() not in native_lower
            ]
            if novel_lines:
                sections.append(
                    "### Texto detectado en gráficos/imágenes (OCR Local)\n\n"
                    + "\n".join(novel_lines)
                )

    if include_ascii and (has_images or has_drawings) and image_path and image_path.exists():
        # Include ASCII preview when visual page has little text or embedded visuals
        if alnum_count < 120 or has_images:
            ascii_art = image_to_ascii(image_path, width=60, max_height=20)
            if ascii_art:
                sections.append(
                    f"```ascii\n{ascii_art}\n```\n"
                    f"*Vista previa ASCII local de elementos visuales en página {page_number}.*"
                )

    final_md = "\n\n".join(s for s in sections if s.strip()).strip()
    if not final_md:
        final_md = f"*Página {page_number} sin texto detectable.*"
    return final_md, " + ".join(dict.fromkeys(used_parts))


def extract_image_local_markdown(
    image_path: Path,
    *,
    title: str | None = None,
    enable_ocr: bool = True,
    include_ascii: bool = True,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    """Convert an image locally using RapidOCR/WinOCR + Pillow metadata + ASCII art."""
    ocr = ocr_engine or get_default_ocr_engine()
    heading = title or image_path.stem
    used_parts: list[str] = ["Pillow"]

    width = height = 0
    fmt = image_path.suffix.lstrip(".").upper() or "IMG"
    size_kb = round(image_path.stat().st_size / 1024.0, 1) if image_path.exists() else 0.0
    try:
        with Image.open(image_path) as img:
            img = ImageOps.exif_transpose(img)
            width, height = img.size
            if img.format:
                fmt = img.format
    except Exception:
        pass

    ocr_text = ""
    if enable_ocr:
        ocr_text, ocr_label = ocr.extract_text(image_path, enhance_cnn=True)
        if ocr_label and ocr_label != "none":
            used_parts.insert(0, ocr_label)

    sections: list[str] = [f"# {heading}"]
    if ocr_text:
        sections.append("## Texto extraído (OCR Local)\n\n" + ocr_text)
    else:
        sections.append("*No se detectó texto legible en la imagen mediante OCR local.*")

    if include_ascii or not ocr_text:
        ascii_art = image_to_ascii(image_path, width=64, max_height=24)
        if ascii_art:
            sections.append(
                f"## Vista previa visual (ASCII)\n\n```ascii\n{ascii_art}\n```"
            )

    meta_parts = [f"Formato: `{fmt}`"]
    if width and height:
        meta_parts.append(f"Dimensiones: `{width}×{height}px`")
    if size_kb:
        meta_parts.append(f"Tamaño: `{size_kb} KB`")
    sections.append("> " + " · ".join(meta_parts))

    return "\n\n".join(sections).strip(), " + ".join(dict.fromkeys(used_parts))


# ── Helpers for Markdown Tables & Local Document Formats ───────────────────────


def _escape_md_cell(val: Any) -> str:
    text = "" if val is None else str(val)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|")
    return re.sub(r"\s+", " ", text).strip()


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    cleaned = [[_escape_md_cell(c) for c in row] for row in rows if any(str(c or "").strip() for c in row)]
    if not cleaned:
        return ""
    col_count = max(len(r) for r in cleaned)
    normalized = [r + [""] * (col_count - len(r)) for r in cleaned]
    header = normalized[0]
    sep = ["---"] * col_count
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for row in normalized[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _format_docx_runs(paragraph: Any) -> str:
    parts: list[str] = []
    for run in paragraph.runs:
        txt = run.text
        if not txt:
            continue
        if run.bold and run.italic:
            parts.append(f"***{txt}***")
        elif run.bold:
            parts.append(f"**{txt}**")
        elif run.italic:
            parts.append(f"*{txt}*")
        else:
            parts.append(txt)
    joined = "".join(parts).strip()
    return joined if joined else (paragraph.text or "").strip()


def _convert_docx_to_markdown(
    source_path: Path,
    *,
    enable_ocr: bool = True,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    from docx import Document
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(source_path))
    blocks: list[str] = []

    # Iterate XML body children directly to preserve exact order of paragraphs and tables
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = _format_docx_runs(para)
            if not text:
                continue
            style_name = (para.style.name or "").lower() if para.style else ""
            if style_name.startswith("heading"):
                m = re.search(r"(\d+)", style_name)
                level = max(1, min(6, int(m.group(1)))) if m else 2
                blocks.append(f"{'#' * level} {para.text.strip()}")
            elif style_name == "title":
                blocks.append(f"# {para.text.strip()}")
            elif style_name == "subtitle":
                blocks.append(f"## {para.text.strip()}")
            elif "list bullet" in style_name:
                blocks.append(f"- {text}")
            elif "list number" in style_name:
                blocks.append(f"1. {text}")
            else:
                blocks.append(text)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
            md_tbl = _rows_to_markdown_table(rows)
            if md_tbl:
                blocks.append(md_tbl)

    # Extract OCR from embedded images inside the DOCX package if enabled
    ocr_sections: list[str] = []
    if enable_ocr:
        ocr = ocr_engine or get_default_ocr_engine()
        img_idx = 0
        for rel in doc.part.rels.values():
            if "image" not in (rel.reltype or ""):
                continue
            try:
                blob = rel.target_part.blob
                ext = Path(str(rel.target_ref)).suffix.lower() or ".png"
                if ext not in IMAGE_EXTENSIONS:
                    continue
                img_idx += 1
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                    tmp.write(blob)
                    tmp_path = Path(tmp.name)
                try:
                    ocr_txt, _ = ocr.extract_text(tmp_path)
                    if ocr_txt:
                        ocr_sections.append(f"### Imagen incrustada {img_idx}\n\n{ocr_txt}")
                finally:
                    tmp_path.unlink(missing_ok=True)
            except Exception:
                continue

    if ocr_sections:
        blocks.append("## Contenido OCR de imágenes incrustadas\n\n" + "\n\n".join(ocr_sections))

    if not blocks:
        blocks.append(f"# {source_path.stem}\n\n*Documento Word vacío.*")

    return _normalize_whitespace("\n\n".join(blocks)), "python-docx (Local)"


def _convert_pptx_to_markdown(
    source_path: Path,
    *,
    enable_ocr: bool = True,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(source_path))
    ocr = ocr_engine or get_default_ocr_engine()
    slides_md: list[str] = [f"# {source_path.stem}"]

    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = [f"## Diapositiva {idx}"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                lines: list[str] = []
                for p in shape.text_frame.paragraphs:
                    txt = p.text.strip()
                    if not txt:
                        continue
                    prefix = "  " * p.level + "- " if p.level > 0 else ""
                    lines.append(f"{prefix}{txt}")
                if lines:
                    parts.append("\n".join(lines))
            if shape.has_table:
                rows = [
                    [cell.text.strip() for cell in row.cells]
                    for row in shape.table.rows
                ]
                md_tbl = _rows_to_markdown_table(rows)
                if md_tbl:
                    parts.append(md_tbl)
            if enable_ocr and shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    ext = f".{shape.image.ext.lower()}"
                    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                        tmp.write(shape.image.blob)
                        tmp_path = Path(tmp.name)
                    try:
                        ocr_txt, _ = ocr.extract_text(tmp_path)
                        if ocr_txt:
                            parts.append(f"> **Texto en imagen (OCR Local):**\n>\n> " + ocr_txt.replace("\n", "\n> "))
                    finally:
                        tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"### Notas del presentador\n\n{notes}")

        slides_md.append("\n\n".join(parts))

    return _normalize_whitespace("\n\n---\n\n".join(slides_md)), "python-pptx (Local)"


def _convert_xlsx_to_markdown(source_path: Path) -> tuple[str, str]:
    import openpyxl

    wb = openpyxl.load_workbook(str(source_path), data_only=True, read_only=True)
    sections: list[str] = [f"# {source_path.stem}"]
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                str_row = ["" if v is None else str(v) for v in row]
                # Trim trailing empty cells
                while str_row and not str_row[-1].strip():
                    str_row.pop()
                if any(c.strip() for c in str_row):
                    rows.append(str_row)
            if rows:
                md_tbl = _rows_to_markdown_table(rows)
                sections.append(f"## Hoja: {sheet_name}\n\n{md_tbl}")
            else:
                sections.append(f"## Hoja: {sheet_name}\n\n*Hoja vacía.*")
    finally:
        wb.close()

    return _normalize_whitespace("\n\n".join(sections)), "openpyxl (Local)"


def _convert_csv_to_markdown(source_path: Path) -> tuple[str, str]:
    raw = _read_text_with_fallback(source_path)
    delimiter = "\t" if source_path.suffix.lower() == ".tsv" else ","
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|")
        delimiter = dialect.delimiter
    except Exception:
        pass
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    table = _rows_to_markdown_table(rows)
    content = f"# {source_path.stem}\n\n{table}" if table else f"# {source_path.stem}\n\n*Archivo tabular vacío.*"
    return content.strip(), "CSV Local"


def _convert_html_to_markdown(source_path: Path) -> tuple[str, str]:
    from bs4 import BeautifulSoup
    from markdownify import markdownify as html_to_md

    raw = _read_text_with_fallback(source_path)
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    body_html = str(soup.body) if soup.body else str(soup)
    converted = _normalize_whitespace(html_to_md(body_html, heading_style="ATX"))
    if title and not converted.startswith("# "):
        converted = f"# {title}\n\n{converted}"
    return converted or f"# {source_path.stem}", "HTML->MD (Local)"


def _convert_rtf_to_markdown(source_path: Path) -> tuple[str, str]:
    raw = _read_text_with_fallback(source_path)
    # Lightweight RTF control-sequence strip preserving paragraphs
    text = re.sub(r"\\par[d]?", "\n", raw)
    text = re.sub(r"\\tab", "\t", text)
    text = re.sub(r"\\'[0-9a-fA-F]{2}", lambda m: bytes.fromhex(m.group(0)[2:]).decode("cp1252", errors="ignore"), text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    text = text.replace("{", "").replace("}", "")
    cleaned = _normalize_whitespace(text)
    return f"# {source_path.stem}\n\n{cleaned}" if cleaned else f"# {source_path.stem}", "RTF Local"


def _convert_svg_to_markdown(
    source_path: Path,
    *,
    enable_ocr: bool = True,
    include_ascii: bool = True,
    dpi: int = 160,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    if source_path.suffix.lower() == ".svgz":
        raw = gzip.decompress(source_path.read_bytes()).decode("utf-8", errors="replace")
    else:
        raw = _read_text_with_fallback(source_path)
    texts: list[str] = []
    width = height = ""
    try:
        root = ET.fromstring(raw)
        width = root.attrib.get("width", "")
        height = root.attrib.get("height", "")
        for elem in root.iter():
            tag = elem.tag.split("}")[-1].lower()
            if tag in {"text", "tspan", "title", "desc"}:
                t = (elem.text or "").strip()
                if t:
                    texts.append(t)
    except Exception:
        pass

    sections = [f"# {source_path.stem}"]
    if width or height:
        sections.append(f"> Gráfico vectorial SVG · Dimensiones: `{width or '?'} × {height or '?'}`")
    if texts:
        sections.append("## Texto extraído del gráfico SVG\n\n" + "\n".join(f"- {t}" for t in texts))

    # Render SVG -> PNG image first via PyMuPDF for visual ASCII/OCR enrichment
    label_parts = ["SVG→Imagen→MD (Local)"]
    try:
        svg_bytes = raw.encode("utf-8", errors="replace")
        with pymupdf.open(stream=svg_bytes, filetype="svg") as svg_doc:
            pdf_bytes = svg_doc.convert_to_pdf()
        with pymupdf.open("pdf", pdf_bytes) as pdf_doc:
            if pdf_doc.page_count > 0:
                with tempfile.TemporaryDirectory(prefix="tmd_svg_") as tmp_dir:
                    png_path = Path(tmp_dir) / "svg_render.png"
                    pdf_doc.load_page(0).get_pixmap(dpi=dpi, alpha=False).save(str(png_path))
                    if enable_ocr and not texts:
                        ocr = ocr_engine or get_default_ocr_engine()
                        ocr_txt, ocr_lbl = ocr.extract_text(png_path)
                        if ocr_txt:
                            sections.append("## Texto OCR desde imagen renderizada\n\n" + ocr_txt)
                            label_parts.append(ocr_lbl)
                    if include_ascii:
                        ascii_art = image_to_ascii(png_path, width=60, max_height=20)
                        if ascii_art:
                            sections.append(f"## Vista previa visual (ASCII)\n\n```ascii\n{ascii_art}\n```")
    except Exception:
        pass

    snippet = raw[:4000]
    sections.append(f"## Definición SVG\n\n```xml\n{snippet}\n```")
    return _normalize_whitespace("\n\n".join(sections)), " + ".join(dict.fromkeys(label_parts))


def _format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _convert_multimedia_to_markdown(
    source_path: Path,
    *,
    enable_ocr: bool = True,
    include_ascii: bool = True,
    dpi: int = 160,
    ocr_engine: LocalOCREngine | None = None,
) -> tuple[str, str]:
    ext = source_path.suffix.lower()
    if ext in VECTOR_MEDIA_EXTENSIONS:
        return _convert_svg_to_markdown(
            source_path,
            enable_ocr=enable_ocr,
            include_ascii=include_ascii,
            dpi=dpi,
            ocr_engine=ocr_engine,
        )

    kind_label = "Audio" if ext in AUDIO_EXTENSIONS else "Video"
    size_bytes = source_path.stat().st_size if source_path.exists() else 0
    size_mb = round(size_bytes / (1024 * 1024), 2)

    rows: list[list[str]] = [
        ["Propiedad", "Valor"],
        ["Archivo original", source_path.name],
        ["Tipo multimedia", kind_label],
        ["Extensión", ext.lstrip(".").upper()],
        ["Tamaño", f"{size_mb} MB ({size_bytes:,} bytes)"],
    ]

    tags_rows: list[list[str]] = [["Etiqueta", "Contenido"]]
    try:
        import mutagen

        media = mutagen.File(str(source_path), easy=True)
        if media is not None:
            info = getattr(media, "info", None)
            if info is not None:
                length = getattr(info, "length", None)
                if length:
                    rows.append(["Duración", _format_duration(float(length))])
                bitrate = getattr(info, "bitrate", None)
                if bitrate:
                    rows.append(["Bitrate", f"{int(bitrate // 1000)} kbps"])
                sample_rate = getattr(info, "sample_rate", None)
                if sample_rate:
                    rows.append(["Frecuencia", f"{sample_rate} Hz"])
                channels = getattr(info, "channels", None)
                if channels:
                    rows.append(["Canales", str(channels)])
            if getattr(media, "tags", None):
                for key, value in list(media.tags.items())[:25]:
                    val_str = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value)
                    if val_str.strip():
                        tags_rows.append([str(key), val_str.strip()[:300]])
    except Exception:
        pass

    sections = [
        f"# {source_path.stem}",
        f"> Ficha multimedia generada localmente para `{source_path.name}`.",
        "## Información del archivo\n\n" + _rows_to_markdown_table(rows),
    ]
    if len(tags_rows) > 1:
        sections.append("## Metadatos incrustados\n\n" + _rows_to_markdown_table(tags_rows))

    # For Video files, extract keyframe images first via ffmpeg, then convert keyframes to MD (OCR + ASCII)
    if ext in VIDEO_EXTENSIONS:
        from backend.ingestors.visual_ingestor import extract_video_keyframes

        with tempfile.TemporaryDirectory(prefix="tmd_video_frames_") as tmp_dir:
            frames = extract_video_keyframes(source_path, Path(tmp_dir), max_frames=5)
            if frames:
                ocr = ocr_engine or get_default_ocr_engine()
                frame_blocks: list[str] = []
                for idx, frame_path in enumerate(frames, start=1):
                    parts: list[str] = [f"### Fotograma {idx}"]
                    if enable_ocr:
                        ocr_txt, _ = ocr.extract_text(frame_path)
                        if ocr_txt:
                            parts.append("**Texto detectado (OCR):**\n\n" + ocr_txt)
                    if include_ascii:
                        ascii_art = image_to_ascii(frame_path, width=56, max_height=18)
                        if ascii_art:
                            parts.append(f"```ascii\n{ascii_art}\n```")
                    frame_blocks.append("\n\n".join(parts))
                if frame_blocks:
                    sections.append(
                        f"## Fotogramas extraídos ({len(frames)} imágenes → MD)\n\n"
                        + "\n\n---\n\n".join(frame_blocks)
                    )
                return (
                    _normalize_whitespace("\n\n".join(sections)),
                    f"FFmpeg ({len(frames)} frames→MD) + Mutagen",
                )

    return _normalize_whitespace("\n\n".join(sections)), "Mutagen Multimedia (Local)"


def _convert_pdf_file_locally(
    pdf_path: Path,
    *,
    enable_ocr: bool = True,
    include_ascii: bool = True,
    dpi: int = 160,
    ocr_engine: LocalOCREngine | None = None,
    prefix_label: str = "",
) -> tuple[str, str]:
    """Render PDF pages to PNG images and convert each page in strict 1..N order."""
    with pymupdf.open(pdf_path) as doc:
        total = doc.page_count
    chunks: list[str] = []
    used_labels: list[str] = [prefix_label] if prefix_label else []
    with tempfile.TemporaryDirectory(prefix="tmd_local_pdf_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for page_num in range(1, total + 1):
            img_path: Path | None = None
            with pymupdf.open(pdf_path) as doc:
                page = doc.load_page(page_num - 1)
                img_path = tmp_root / f"page_{page_num:04d}.png"
                page.get_pixmap(dpi=dpi, alpha=False).save(str(img_path))
            page_md, label = extract_pdf_page_local_markdown(
                pdf_path,
                page_num,
                img_path,
                enable_ocr=enable_ocr,
                include_ascii=include_ascii,
                ocr_engine=ocr_engine,
            )
            used_labels.append(label)
            chunks.append(f"<!-- page:{page_num} -->\n\n{page_md}")
    combined_label = " + ".join(dict.fromkeys(l for l in used_labels if l)) or "PyMuPDF4LLM (Local)"
    return ("\n\n---\n\n".join(chunks) + "\n") if chunks else "", combined_label


def convert_file_locally(
    source_path: Path,
    *,
    enable_ocr: bool = True,
    include_ascii: bool = True,
    dpi: int = 160,
    ocr_engine: LocalOCREngine | None = None,
    model_tier: str | None = None,
) -> tuple[str, str]:
    """Convert any supported local file to Markdown completely offline.

    Applies tiered optimization:
    - Images / SVG -> best CNN preprocessing + RapidOCR PP-OCRv4 CNN.
    - PDFs / Presentations -> balanced medium tier (or promoted high CNN if heavy/HD-rich).
    - Word / Spreadsheets / Text -> lightweight small tier (promoted if heavy/HD-rich).
    - GIFs / Videos -> rejected (not converted to Markdown).
    """
    ext = source_path.suffix.lower()

    if ext in EXCLUDED_MULTIMEDIA_EXTENSIONS:
        raise ValueError(explain_skip_reason(source_path))

    # 1. Existing Markdown files are preserved completely untouched
    if ext in MARKDOWN_EXTENSIONS:
        return _read_text_with_fallback(source_path), "Markdown original (sin cambios)"

    # 2. Standalone images (supports multi-frame TIFF + HEIC/AVIF via ffmpeg fallback)
    if ext in IMAGE_EXTENSIONS:
        from backend.ingestors.image_ingestor import decode_image_frames

        with tempfile.TemporaryDirectory(prefix="tmd_img_frames_") as tmp_dir:
            frames = decode_image_frames(source_path, Path(tmp_dir))
            if len(frames) > 1:
                chunks: list[str] = []
                used_labels: list[str] = []
                for idx, frame_path in enumerate(frames, start=1):
                    md_part, lbl = extract_image_local_markdown(
                        frame_path,
                        title=f"{source_path.stem} — Página {idx}",
                        enable_ocr=enable_ocr,
                        include_ascii=include_ascii,
                        ocr_engine=ocr_engine,
                    )
                    used_labels.append(lbl)
                    chunks.append(f"<!-- page:{idx} -->\n\n{md_part}")
                return "\n\n---\n\n".join(chunks) + "\n", " + ".join(dict.fromkeys(used_labels))
            target_img = frames[0] if frames else source_path
            return extract_image_local_markdown(
                target_img,
                title=source_path.stem,
                enable_ocr=enable_ocr,
                include_ascii=include_ascii,
                ocr_engine=ocr_engine,
            )

    # 3. PDFs (full ordered multi-page local conversion via page PNG images)
    if ext in PDF_EXTENSIONS:
        return _convert_pdf_file_locally(
            source_path,
            enable_ocr=enable_ocr,
            include_ascii=include_ascii,
            dpi=dpi,
            ocr_engine=ocr_engine,
        )

    # 4. Structured modern Office documents (.docx/.pptx/.xlsx/.xlsm):
    #    preserve exact headings/tables/slides/sheets + OCR on embedded images
    if ext in {".docx", ".docm", ".dotx"}:
        return _convert_docx_to_markdown(source_path, enable_ocr=enable_ocr, ocr_engine=ocr_engine)
    if ext in {".pptx", ".pptm", ".ppsx", ".potx"}:
        return _convert_pptx_to_markdown(source_path, enable_ocr=enable_ocr, ocr_engine=ocr_engine)
    if ext in {".xlsx", ".xlsm", ".xltx"}:
        return _convert_xlsx_to_markdown(source_path)

    # 5. Legacy Office (.doc, .ppt, .xls, .xlsb, .odt, .odp, .ods) & PyMuPDF eBooks/XPS
    #    converted FIRST to PDF -> PNG images -> Markdown!
    if ext in (OFFICE_DOC_EXTENSIONS - {".rtf"}) | PYMUPDF_DOC_EXTENSIONS:
        from backend.ingestors.visual_ingestor import convert_document_to_pdf

        pdf_path, renderer_label = convert_document_to_pdf(source_path)
        return _convert_pdf_file_locally(
            pdf_path,
            enable_ocr=enable_ocr,
            include_ascii=include_ascii,
            dpi=dpi,
            ocr_engine=ocr_engine,
            prefix_label=f"{renderer_label}→Imágenes→MD",
        )

    # 6. Text / Web / Tabular / Structured / Code formats
    if ext in {".csv", ".tsv"}:
        return _convert_csv_to_markdown(source_path)
    if ext in {".html", ".htm", ".xhtml"}:
        return _convert_html_to_markdown(source_path)
    if ext == ".rtf":
        return _convert_rtf_to_markdown(source_path)
    if ext in {".txt", ".log", ".rst", ".adoc", ".org", ".mdx", ".tex", ".bib"}:
        body = _normalize_whitespace(_read_text_with_fallback(source_path))
        if not body:
            return f"# {source_path.stem}\n\n*Archivo de texto vacío.*", "Texto Local"
        return body, "Texto Local"
    if ext in (
        {".json", ".jsonl", ".xml", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties"}
        | CODE_DOC_EXTENSIONS
    ):
        lang = ext.lstrip(".")
        body = _read_text_with_fallback(source_path).strip()
        return f"# {source_path.stem}\n\n```{lang}\n{body}\n```", f"{lang.upper()} Local"

    # 7. Multimedia (SVG / Audio / Video)
    if ext in MULTIMEDIA_EXTENSIONS:
        return _convert_multimedia_to_markdown(
            source_path,
            enable_ocr=enable_ocr,
            include_ascii=include_ascii,
            dpi=dpi,
            ocr_engine=ocr_engine,
        )

    raise ValueError(f"Formato '{ext}' no soportado para conversión local.")
