from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import html as html_lib
import io
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pymupdf
from PIL import Image

from backend.ingestors.base import BaseIngestor, PageAsset
from backend.ingestors.pdf_ingestor import _render_single_pdf_page
from backend.local_engine import (
    PYMUPDF_DOC_EXTENSIONS,
    SHEET_OFFICE_EXTENSIONS,
    SLIDE_OFFICE_EXTENSIONS,
    VECTOR_MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    VISUAL_DOCUMENT_EXTENSIONS,
    WORD_OFFICE_EXTENSIONS,
    _convert_multimedia_to_markdown,
    _convert_rtf_to_markdown,
    detect_ms_office_apps,
    find_ffmpeg_path,
    find_libreoffice_path,
)

_OFFICE_LOCK = threading.Lock()
_CACHE_ROOT = Path(tempfile.gettempdir()) / "todos_a_md_visual_cache"


def _file_cache_key(source_path: Path) -> str:
    resolved = source_path.resolve()
    st = resolved.stat()
    raw = f"{resolved}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()[:24]


def _ps_escape(text: str) -> str:
    return text.replace("'", "''")


def _convert_via_libreoffice(source_path: Path, dest_pdf: Path) -> bool:
    soffice = find_libreoffice_path()
    if not soffice:
        return False
    with _OFFICE_LOCK:
        with tempfile.TemporaryDirectory(prefix="tmd_lo_") as tmp_dir:
            tmp_out = Path(tmp_dir)
            try:
                proc = subprocess.run(
                    [
                        soffice,
                        "--headless",
                        "--nologo",
                        "--nofirststartwizard",
                        "--convert-to",
                        "pdf",
                        "--outdir",
                        str(tmp_out),
                        str(source_path.resolve()),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if proc.returncode != 0:
                    return False
                pdfs = list(tmp_out.glob("*.pdf"))
                if not pdfs or pdfs[0].stat().st_size == 0:
                    return False
                dest_pdf.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(pdfs[0], dest_pdf)
                return dest_pdf.exists() and dest_pdf.stat().st_size > 0
            except Exception:
                return False


def _convert_via_ms_office_com(source_path: Path, dest_pdf: Path) -> tuple[bool, str]:
    """Use installed Microsoft Word / PowerPoint / Excel COM on Windows for pixel-faithful PDF export."""
    if platform.system().lower() != "windows":
        return False, ""
    if os.environ.get("TODOS_A_MD_DISABLE_OFFICE_COM", "").strip().lower() in {"1", "true", "yes"}:
        return False, ""

    ext = source_path.suffix.lower()
    apps = detect_ms_office_apps()
    src_str = _ps_escape(str(source_path.resolve()))
    dest_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = dest_pdf.with_suffix(".com.tmp.pdf")
    pdf_str = _ps_escape(str(tmp_pdf.resolve()))

    if ext in WORD_OFFICE_EXTENSIONS and apps.get("word"):
        label = "Word COM"
        ps_script = f"""
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject Word.Application
$app.Visible = $false
$app.DisplayAlerts = 0
$doc = $null
try {{
    $doc = $app.Documents.Open('{src_str}', $false, $true)
    $doc.ExportAsFixedFormat('{pdf_str}', 17)
}} finally {{
    if ($doc) {{ $doc.Close(0) | Out-Null }}
    $app.Quit() | Out-Null
    [System.Runtime.Interopservices.Marshal]::ReleaseComObject($app) | Out-Null
}}
"""
    elif ext in SLIDE_OFFICE_EXTENSIONS and apps.get("powerpoint"):
        label = "PowerPoint COM"
        ps_script = f"""
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject PowerPoint.Application
$pres = $null
try {{
    $pres = $app.Presentations.Open('{src_str}', -1, 0, 0)
    $pres.SaveAs('{pdf_str}', 32)
}} finally {{
    if ($pres) {{ $pres.Close() | Out-Null }}
    $app.Quit() | Out-Null
    [System.Runtime.Interopservices.Marshal]::ReleaseComObject($app) | Out-Null
}}
"""
    elif ext in SHEET_OFFICE_EXTENSIONS and apps.get("excel"):
        label = "Excel COM"
        ps_script = f"""
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject Excel.Application
$app.Visible = $false
$app.DisplayAlerts = $false
$wb = $null
try {{
    $wb = $app.Workbooks.Open('{src_str}', 0, $true)
    foreach ($ws in $wb.Worksheets) {{
        $ws.PageSetup.Zoom = $false
        $ws.PageSetup.FitToPagesWide = 1
        $ws.PageSetup.FitToPagesTall = $false
    }}
    $wb.ExportAsFixedFormat(0, '{pdf_str}')
}} finally {{
    if ($wb) {{ $wb.Close($false) | Out-Null }}
    $app.Quit() | Out-Null
    [System.Runtime.Interopservices.Marshal]::ReleaseComObject($app) | Out-Null
}}
"""
    else:
        return False, ""

    with _OFFICE_LOCK:
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            if proc.returncode == 0 and tmp_pdf.exists() and tmp_pdf.stat().st_size > 0:
                os.replace(tmp_pdf, dest_pdf)
                return True, label
        except Exception:
            pass
        finally:
            tmp_pdf.unlink(missing_ok=True)
    return False, ""


def _render_html_to_pdf_story(html_body: str, dest_pdf: Path, *, landscape: bool = False) -> None:
    """Render structured HTML into a clean multi-page PDF using PyMuPDF's native Story engine."""
    css = """
    <style>
      body { font-family: sans-serif; font-size: 10.5pt; color: #111827; line-height: 1.45; }
      h1 { font-size: 18pt; color: #0f172a; margin: 10px 0 8px; border-bottom: 1px solid #cbd5e1; padding-bottom: 4px; }
      h2 { font-size: 14pt; color: #1e293b; margin: 12px 0 6px; }
      h3 { font-size: 12pt; color: #334155; margin: 10px 0 4px; }
      p { margin: 5px 0; }
      ul, ol { margin: 5px 0 5px 18px; }
      table { border-collapse: collapse; width: 100%; margin: 8px 0 12px; font-size: 9pt; }
      th, td { border: 1px solid #94a3b8; padding: 4px 6px; text-align: left; vertical-align: top; }
      th { background: #e2e8f0; font-weight: bold; }
      img { max-width: 100%; height: auto; margin: 6px 0; }
      .slide-box { border: 1px solid #94a3b8; border-radius: 6px; padding: 12px 16px; margin-bottom: 14px; background: #f8fafc; }
      .notes { font-size: 9pt; color: #475569; border-left: 3px solid #3b82f6; padding-left: 8px; margin-top: 8px; }
      .page-break { page-break-before: always; }
    </style>
    """
    full_html = f"<html><head>{css}</head><body>{html_body}</body></html>"
    story = pymupdf.Story(html=full_html)
    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    mediabox = pymupdf.paper_rect("a4-l") if landscape else pymupdf.paper_rect("a4")
    where = mediabox + (32, 32, -32, -32)
    more = 1
    pages_written = 0
    while more and pages_written < 500:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
        pages_written += 1
    writer.close()
    dest_pdf.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = dest_pdf.with_suffix(".story.tmp.pdf")
    tmp_pdf.write_bytes(buf.getvalue())
    os.replace(tmp_pdf, dest_pdf)


def _docx_to_html(source_path: Path) -> str:
    from docx import Document
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(source_path))
    parts: list[str] = []
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = (para.text or "").strip()
            if not text:
                continue
            style = (para.style.name or "").lower() if para.style else ""
            esc = html_lib.escape(text)
            if style.startswith("heading"):
                m = re.search(r"(\d+)", style)
                lvl = max(1, min(6, int(m.group(1)))) if m else 2
                parts.append(f"<h{lvl}>{esc}</h{lvl}>")
            elif style == "title":
                parts.append(f"<h1>{esc}</h1>")
            elif style == "subtitle":
                parts.append(f"<h2>{esc}</h2>")
            else:
                parts.append(f"<p>{esc}</p>")
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            rows_html: list[str] = []
            for r_idx, row in enumerate(tbl.rows):
                tag = "th" if r_idx == 0 else "td"
                cells = "".join(f"<{tag}>{html_lib.escape(c.text.strip())}</{tag}>" for c in row.cells)
                rows_html.append(f"<tr>{cells}</tr>")
            if rows_html:
                parts.append(f"<table>{''.join(rows_html)}</table>")

    # Embed pictures from DOCX so visual pages preserve diagrams/charts
    for rel in doc.part.rels.values():
        if "image" not in (rel.reltype or ""):
            continue
        try:
            blob = rel.target_part.blob
            ext = Path(str(rel.target_ref)).suffix.lower().lstrip(".")
            mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext or 'png'}"
            b64 = base64.b64encode(blob).decode("ascii")
            parts.append(f'<div><img src="data:{mime};base64,{b64}" /></div>')
        except Exception:
            continue

    return "\n".join(parts) or f"<h1>{html_lib.escape(source_path.stem)}</h1>"


def _pptx_to_html(source_path: Path) -> str:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = Presentation(str(source_path))
    slides_html: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        cls = "slide-box page-break" if idx > 1 else "slide-box"
        inner: list[str] = [f"<h2>Diapositiva {idx}</h2>"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    txt = p.text.strip()
                    if txt:
                        inner.append(f"<p>{html_lib.escape(txt)}</p>")
            if shape.has_table:
                rows_html: list[str] = []
                for r_idx, row in enumerate(shape.table.rows):
                    tag = "th" if r_idx == 0 else "td"
                    cells = "".join(f"<{tag}>{html_lib.escape(c.text.strip())}</{tag}>" for c in row.cells)
                    rows_html.append(f"<tr>{cells}</tr>")
                if rows_html:
                    inner.append(f"<table>{''.join(rows_html)}</table>")
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    ext = shape.image.ext.lower()
                    mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
                    b64 = base64.b64encode(shape.image.blob).decode("ascii")
                    inner.append(f'<div><img src="data:{mime};base64,{b64}" /></div>')
                except Exception:
                    pass
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                inner.append(f'<div class="notes"><strong>Notas:</strong> {html_lib.escape(notes)}</div>')
        slides_html.append(f'<div class="{cls}">{"".join(inner)}</div>')
    return "\n".join(slides_html) or f"<h1>{html_lib.escape(source_path.stem)}</h1>"


def _xlsx_to_html(source_path: Path) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(str(source_path), data_only=True, read_only=True)
    sections: list[str] = []
    try:
        for s_idx, sheet_name in enumerate(wb.sheetnames):
            ws = wb[sheet_name]
            cls = "page-break" if s_idx > 0 else ""
            rows_html: list[str] = []
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                vals = ["" if v is None else str(v) for v in row]
                while vals and not vals[-1].strip():
                    vals.pop()
                if not any(v.strip() for v in vals):
                    continue
                tag = "th" if row_count == 0 else "td"
                cells = "".join(f"<{tag}>{html_lib.escape(v)}</{tag}>" for v in vals)
                rows_html.append(f"<tr>{cells}</tr>")
                row_count += 1
                if row_count >= 500:
                    break
            heading = f'<h2 class="{cls}">Hoja: {html_lib.escape(sheet_name)}</h2>'
            if rows_html:
                sections.append(f"{heading}<table>{''.join(rows_html)}</table>")
            else:
                sections.append(f"{heading}<p><em>Hoja vacía.</em></p>")
    finally:
        wb.close()
    return "\n".join(sections) or f"<h1>{html_lib.escape(source_path.stem)}</h1>"


def _extract_legacy_binary_text(source_path: Path) -> str:
    """Last-resort readable text extraction from legacy OLE Office binaries (.doc/.ppt/.xls)."""
    raw = source_path.read_bytes()
    # Extract UTF-16LE runs (common in Word/PowerPoint/Excel BIFF streams)
    utf16_chunks = re.findall(rb"(?:[\x20-\x7e\xa0-\xff]\x00){4,}", raw)
    decoded: list[str] = []
    for chunk in utf16_chunks:
        try:
            txt = chunk.decode("utf-16le", errors="ignore").strip()
            if len(txt) >= 4 and not txt.startswith(("Root Entry", "SummaryInformation")):
                decoded.append(txt)
        except Exception:
            continue
    if not decoded:
        ascii_chunks = re.findall(rb"[\x20-\x7e]{6,}", raw)
        decoded = [c.decode("latin-1", errors="ignore").strip() for c in ascii_chunks[:400]]
    unique_lines = list(dict.fromkeys(decoded))[:400]
    return "\n".join(unique_lines)


def _convert_via_story_fallback(source_path: Path, dest_pdf: Path) -> str:
    ext = source_path.suffix.lower()
    if ext in {".docx", ".docm", ".dotx"}:
        _render_html_to_pdf_story(_docx_to_html(source_path), dest_pdf, landscape=False)
        return "DOCX→PDF Story"
    if ext in {".pptx", ".pptm", ".ppsx", ".potx"}:
        _render_html_to_pdf_story(_pptx_to_html(source_path), dest_pdf, landscape=True)
        return "PPTX→PDF Story"
    if ext in {".xlsx", ".xlsm", ".xltx"}:
        _render_html_to_pdf_story(_xlsx_to_html(source_path), dest_pdf, landscape=True)
        return "XLSX→PDF Story"
    if ext == ".rtf":
        md, _ = _convert_rtf_to_markdown(source_path)
        paras = "".join(f"<p>{html_lib.escape(ln)}</p>" for ln in md.splitlines() if ln.strip())
        _render_html_to_pdf_story(paras or f"<h1>{html_lib.escape(source_path.stem)}</h1>", dest_pdf)
        return "RTF→PDF Story"
    # Legacy .doc/.ppt/.xls/.odt/.odp/.ods fallback if neither Office nor LibreOffice is installed
    extracted = _extract_legacy_binary_text(source_path)
    if extracted:
        body = f"<h1>{html_lib.escape(source_path.stem)}</h1>" + "".join(
            f"<p>{html_lib.escape(ln)}</p>" for ln in extracted.splitlines() if ln.strip()
        )
        _render_html_to_pdf_story(body, dest_pdf)
        return f"{ext.lstrip('.').upper()}→PDF Fallback"
    raise RuntimeError(
        f"No se pudo renderizar '{source_path.name}' ({ext}) a PDF/imágenes. "
        "Instala Microsoft Office o LibreOffice para soporte completo de documentos legacy."
    )


def convert_document_to_pdf(source_path: Path) -> tuple[Path, str]:
    """Convert any visual document (Office, eBook, XPS, SVG) FIRST to a cached PDF for page-image rasterization."""
    _CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    cache_key = _file_cache_key(source_path)
    dest_pdf = _CACHE_ROOT / f"{cache_key}.pdf"
    if dest_pdf.exists() and dest_pdf.stat().st_size > 0:
        return dest_pdf, "PDF cacheado"

    ext = source_path.suffix.lower()

    # 1. PyMuPDF native visual formats (SVG, EPUB, XPS, FB2, CBZ)
    if ext in VECTOR_MEDIA_EXTENSIONS:
        raw_bytes = gzip.decompress(source_path.read_bytes()) if ext == ".svgz" else source_path.read_bytes()
        with pymupdf.open(stream=raw_bytes, filetype="svg") as svg_doc:
            pdf_bytes = svg_doc.convert_to_pdf()
        tmp_pdf = dest_pdf.with_suffix(".svg.tmp.pdf")
        tmp_pdf.write_bytes(pdf_bytes)
        os.replace(tmp_pdf, dest_pdf)
        return dest_pdf, "PyMuPDF SVG"

    if ext in PYMUPDF_DOC_EXTENSIONS:
        with pymupdf.open(source_path) as doc:
            pdf_bytes = doc.convert_to_pdf()
        tmp_pdf = dest_pdf.with_suffix(".mupdf.tmp.pdf")
        tmp_pdf.write_bytes(pdf_bytes)
        os.replace(tmp_pdf, dest_pdf)
        return dest_pdf, f"PyMuPDF ({ext.lstrip('.').upper()})"

    # 2. LibreOffice headless (fast, cross-platform, high fidelity)
    if _convert_via_libreoffice(source_path, dest_pdf):
        return dest_pdf, "LibreOffice"

    # 3. Windows Microsoft Office COM (pixel-accurate Word/PowerPoint/Excel rendering)
    ok_com, com_label = _convert_via_ms_office_com(source_path, dest_pdf)
    if ok_com:
        return dest_pdf, com_label

    # 4. Pure-Python HTML -> PyMuPDF Story fallback (zero external dependencies)
    story_label = _convert_via_story_fallback(source_path, dest_pdf)
    return dest_pdf, story_label


class VisualDocumentIngestor(BaseIngestor):
    """Ingestor that converts Office docs (.doc/.docx/.ppt/.pptx/.xls/.xlsx/.odt/.odp/.ods/.rtf),
    eBooks/XPS, and SVG FIRST to page PNG images, and then feeds those images into the Markdown pipeline.
    """

    source_type = "document"
    supported_extensions = tuple(sorted(VISUAL_DOCUMENT_EXTENSIONS))

    def count_pages(self, source_path: Path) -> int:
        pdf_path, _label = convert_document_to_pdf(source_path)
        with pymupdf.open(pdf_path) as doc:
            return max(1, doc.page_count)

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
        pdf_path, _renderer_label = await asyncio.to_thread(convert_document_to_pdf, source_path)

        with pymupdf.open(pdf_path) as doc:
            total_pages = doc.page_count
        if total_pages <= 0:
            return

        loop = asyncio.get_running_loop()
        workers = max(1, min(render_workers, total_pages))
        prefetch = max(workers * 2, 4)

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="doc-render") as pool:
            pending: dict[int, asyncio.Future[PageAsset]] = {}
            next_to_submit = 1

            def submit_until_full() -> None:
                nonlocal next_to_submit
                while next_to_submit <= total_pages and len(pending) < prefetch:
                    page_num = next_to_submit
                    pending[page_num] = loop.run_in_executor(
                        pool,
                        _render_single_pdf_page,
                        pdf_path,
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
                done_page_nums = [pnum for pnum, fut in pending.items() if fut in done]
                for pnum in sorted(done_page_nums):
                    fut = pending.pop(pnum)
                    asset = await fut
                    asset.source_path = source_path
                    asset.rendered_pdf_path = pdf_path
                    submit_until_full()
                    yield asset


# ── Video -> Keyframe PNG Images -> Markdown ──────────────────────────────────


def _probe_video_duration(source_path: Path, ffmpeg_path: str) -> float:
    ffprobe = str(Path(ffmpeg_path).with_name("ffprobe.exe" if platform.system().lower() == "windows" else "ffprobe"))
    if not Path(ffprobe).exists():
        ffprobe = shutil.which("ffprobe") or ""
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(source_path.resolve()),
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return max(0.0, float(proc.stdout.strip()))
        except Exception:
            pass
    try:
        import mutagen

        media = mutagen.File(str(source_path))
        if media is not None and getattr(media, "info", None) and getattr(media.info, "length", None):
            return max(0.0, float(media.info.length))
    except Exception:
        pass
    return 0.0


def extract_video_keyframes(
    source_path: Path,
    output_dir: Path,
    *,
    max_frames: int = 6,
) -> list[Path]:
    """Extract representative PNG keyframe images from a video using ffmpeg."""
    ffmpeg = find_ffmpeg_path()
    if not ffmpeg:
        return []
    output_dir.mkdir(parents=True, exist_ok=True)
    duration = _probe_video_duration(source_path, ffmpeg)
    fps_expr = f"fps={max(0.05, max_frames / max(duration, 1.0)):.4f}" if duration > 1.0 else "fps=1"
    pattern = str(output_dir / "frame_%04d.png")
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source_path.resolve()),
                "-vf",
                f"{fps_expr},scale='min(1280,iw)':-2",
                "-frames:v",
                str(max(1, max_frames)),
                pattern,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return []
        return sorted(output_dir.glob("frame_*.png"))
    except Exception:
        return []


class VideoKeyframeIngestor(BaseIngestor):
    """Ingestor for video files: extracts PNG keyframes FIRST, then converts keyframes to Markdown."""

    source_type = "multimedia"
    supported_extensions = tuple(sorted(VIDEO_EXTENSIONS))

    def _cached_frames(self, source_path: Path) -> list[Path]:
        cache_dir = _CACHE_ROOT / f"vid_{_file_cache_key(source_path)}"
        existing = sorted(cache_dir.glob("frame_*.png")) if cache_dir.exists() else []
        if existing:
            return existing
        return extract_video_keyframes(source_path, cache_dir, max_frames=6)

    def count_pages(self, source_path: Path) -> int:
        frames = self._cached_frames(source_path)
        return max(1, len(frames))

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
        frames = await asyncio.to_thread(self._cached_frames, source_path)
        if not frames:
            md_content, label = await asyncio.to_thread(
                _convert_multimedia_to_markdown,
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
            return

        total = len(frames)
        for idx, frame in enumerate(frames, start=1):
            out_path = output_dir / f"page_{idx:04d}.png"
            await asyncio.to_thread(shutil.copy2, frame, out_path)
            width = height = 0
            try:
                with Image.open(out_path) as im:
                    width, height = im.size
            except Exception:
                pass
            yield PageAsset(
                page_number=idx,
                image_path=out_path,
                mime_type="image/png",
                width=width,
                height=height,
                text_hint=f"Fotograma {idx} de {total} extraído del video '{source_path.name}'. Describe escena, texto visible y diagramas.",
                has_embedded_images=True,
                source_path=source_path,
            )
