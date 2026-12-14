from __future__ import annotations

import io
import wave
import zipfile
from pathlib import Path

import docx
import httpx
import openpyxl
import pymupdf
import pytest
from PIL import Image, ImageDraw
from pptx import Presentation

from backend.config import Settings
from backend.main import create_app


def _make_pdf(path: Path, pages_text: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for idx, text in enumerate(pages_text, start=1):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 90), f"Capitulo {idx}", fontsize=18)
        page.insert_text((72, 130), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def _make_ocr_image(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (520, 120), "white")
    draw = ImageDraw.Draw(img)
    draw.text((24, 42), text, fill="black")
    img.save(path, format="PNG")
    return path


def _make_docx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    d = docx.Document()
    d.add_heading("Informe Trimestral", level=1)
    d.add_paragraph("Resumen ejecutivo generado en Word.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Area"
    tbl.cell(0, 1).text = "Estado"
    tbl.cell(1, 0).text = "Ingenieria"
    tbl.cell(1, 1).text = "Completado"
    d.save(str(path))
    return path


def _make_xlsx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ventas"
    ws.append(["Producto", "Cantidad"])
    ws.append(["Sensor Eco", 42])
    wb.save(str(path))
    return path


def _make_pptx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Arquitectura Local"
    slide.placeholders[1].text = "Cola de mensajes ordenada para documentos."
    prs.save(str(path))
    return path


def _make_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)  # 1 second of silence
    return path


@pytest.mark.asyncio
async def test_local_processing_settings_and_single_files_without_api_keys(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    pdf_path = _make_pdf(
        tmp_path / "guia_local.pdf",
        ["Texto pagina uno en modo local.", "Texto pagina dos en modo local."],
    )
    img_path = _make_ocr_image(tmp_path / "nota_tablero.png", "FACTURA LOCAL 2026")
    docx_path = _make_docx(tmp_path / "informe.docx")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Verify processing settings default to local and report capabilities
            cfg_res = await client.get("/api/settings/processing")
            assert cfg_res.status_code == 200
            cfg = cfg_res.json()
            assert cfg["processing_mode"] == "local"
            assert cfg["capabilities"]["pymupdf4llm"] is True
            assert cfg["capabilities"]["rapidocr"] is True
            assert cfg["capabilities"]["python_docx"] is True

            # Persist an update and verify
            upd = await client.put(
                "/api/settings/processing",
                json={"folder_queue_concurrency": 2, "local_include_ascii": True},
            )
            assert upd.status_code == 200
            assert upd.json()["folder_queue_concurrency"] == 2

            # 2. Disable ALL providers in the AI pool to prove Local PC works with ZERO API keys
            providers = (await client.get("/api/providers")).json()
            for p in providers:
                await client.put(f"/api/providers/{p['id']}", json={"enabled": False})
            health = (await client.get("/api/health")).json()
            assert health["enabled_providers"] == 0

            # 3. Process PDF locally
            with pdf_path.open("rb") as f:
                res_pdf = await client.post(
                    "/api/jobs",
                    files={"file": ("guia_local.pdf", f, "application/pdf")},
                    data={"processing_mode": "local", "dpi": "120"},
                )
            assert res_pdf.status_code == 201
            pdf_job = res_pdf.json()
            assert pdf_job["processing_mode"] == "local"
            await app.state.runtime.engine.wait_for_job(pdf_job["id"])

            pdf_md = (await client.get(f"/api/jobs/{pdf_job['id']}/markdown")).text
            assert pdf_md.index("<!-- page:1 -->") < pdf_md.index("<!-- page:2 -->")
            assert "Texto pagina uno en modo local" in pdf_md
            assert "Texto pagina dos en modo local" in pdf_md

            # 4. Process Image locally with RapidOCR
            with img_path.open("rb") as f:
                res_img = await client.post(
                    "/api/jobs",
                    files={"file": ("nota_tablero.png", f, "image/png")},
                    data={"processing_mode": "local", "dpi": "120"},
                )
            assert res_img.status_code == 201
            img_job = res_img.json()
            await app.state.runtime.engine.wait_for_job(img_job["id"])

            img_md = (await client.get(f"/api/jobs/{img_job['id']}/markdown")).text
            assert "FACTURA" in img_md.upper()

            # 5. Process DOCX directly in single-file mode
            with docx_path.open("rb") as f:
                res_docx = await client.post(
                    "/api/jobs",
                    files={
                        "file": (
                            "informe.docx",
                            f,
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        )
                    },
                    data={"processing_mode": "local"},
                )
            assert res_docx.status_code == 201
            docx_job = res_docx.json()
            await app.state.runtime.engine.wait_for_job(docx_job["id"])
            docx_md = (await client.get(f"/api/jobs/{docx_job['id']}/markdown")).text
            assert "# Informe Trimestral" in docx_md
            assert "| Area | Estado |" in docx_md

            # 6. Recent feed includes our single-file conversions
            recent = (await client.get("/api/recent-markdown")).json()
            recent_names = {r["output_filename"] for r in recent}
            assert {"guia_local.md", "nota_tablero.md", "informe.md"}.issubset(recent_names)


@pytest.mark.asyncio
async def test_folder_batch_mirrored_eco_carpeta_md_preserves_order_and_md_files(
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    # Build a realistic nested folder named "eco_carpeta"
    eco_dir = tmp_path / "eco_carpeta"
    eco_dir.mkdir()

    original_md_content = "# Introduccion Original\n\nEste archivo .md NO debe modificarse.\n"
    (eco_dir / "01_intro.md").write_text(original_md_content, encoding="utf-8")
    _make_pdf(
        eco_dir / "02_manual.pdf",
        ["Pagina 1 del manual eco.", "Pagina 2 del manual eco."],
    )
    _make_ocr_image(eco_dir / "03_nota_foto.png", "ECO CARPETA OCR")

    docs_dir = eco_dir / "docs"
    _make_docx(docs_dir / "01_informe.docx")
    _make_xlsx(docs_dir / "02_datos.xlsx")
    _make_pptx(docs_dir / "03_slides.pptx")
    (docs_dir / "04_web.html").write_text(
        "<html><head><title>Web Eco</title></head><body><h1>Hola Web</h1><p>Parrafo HTML.</p></body></html>",
        encoding="utf-8",
    )
    # Collision test: existing readme.md + readme.txt in same subfolder
    readme_md_text = "# Readme Original\n\nConservado tal cual.\n"
    (docs_dir / "readme.md").write_text(readme_md_text, encoding="utf-8")
    (docs_dir / "readme.txt").write_text("Contenido adicional en TXT.", encoding="utf-8")

    media_dir = eco_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "diagrama.svg").write_text(
        '<svg width="200" height="100"><text x="10" y="50">Nodo Solar</text></svg>',
        encoding="utf-8",
    )
    _make_wav(media_dir / "audio_demo.wav")

    # Empty folder to verify mirrored folder tree
    (eco_dir / "sub_vacia").mkdir()

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Scan preview
            scan_res = await client.post(
                "/api/folders/scan",
                json={"source_folder_path": str(eco_dir)},
            )
            assert scan_res.status_code == 200
            scan = scan_res.json()
            expected_out = tmp_path / "eco_carpeta_md"
            assert scan["folder_name"] == "eco_carpeta"
            assert Path(scan["output_folder_path"]).resolve() == expected_out.resolve()
            assert scan["markdown_files"] == 2
            assert scan["convertible_files"] == 9
            assert scan["total_files"] == 11

            # 2. Enqueue folder processing in LOCAL mode (ordered queue)
            proc_res = await client.post(
                "/api/folders/process",
                json={
                    "source_folder_path": str(eco_dir),
                    "processing_mode": "local",
                    "queue_concurrency": 1,
                    "local_ocr_enabled": True,
                    "local_include_ascii": True,
                    "dpi": 120,
                },
            )
            assert proc_res.status_code == 201
            batch = proc_res.json()
            assert batch["folder_name"] == "eco_carpeta"
            assert Path(batch["output_folder_path"]).resolve() == expected_out.resolve()

            await app.state.runtime.folder_queue.wait_for_batch(batch["id"])

            # 3. Verify batch detail & strict ascending order_index
            detail = (await client.get(f"/api/folders/{batch['id']}")).json()
            assert detail["batch"]["status"] == "completed"
            assert detail["batch"]["failed_files"] == 0
            assert detail["batch"]["copied_md_files"] == 2
            assert detail["batch"]["completed_files"] == 11

            items = detail["items"]
            order_indices = [it["order_index"] for it in items]
            assert order_indices == list(range(1, 12))

            # 4. Verify mirrored directory structure on disk: eco_carpeta_md/...
            assert expected_out.exists()
            assert (expected_out / "sub_vacia").is_dir()

            # Existing .md files MUST be untouched and in exact same relative paths
            assert (expected_out / "01_intro.md").read_text(encoding="utf-8") == original_md_content
            assert (expected_out / "docs" / "readme.md").read_text(encoding="utf-8") == readme_md_text
            # Colliding .txt did not overwrite readme.md
            assert "Contenido adicional en TXT" in (expected_out / "docs" / "readme__txt.md").read_text(encoding="utf-8")

            # PDF converted with exact stem name & page order 1..2
            manual_md = (expected_out / "02_manual.md").read_text(encoding="utf-8")
            assert manual_md.index("<!-- page:1 -->") < manual_md.index("<!-- page:2 -->")
            assert "Pagina 1 del manual eco" in manual_md
            assert "Pagina 2 del manual eco" in manual_md

            # Image converted with local OCR
            img_md = (expected_out / "03_nota_foto.md").read_text(encoding="utf-8")
            assert "ECO" in img_md.upper()

            # Office & HTML docs converted in mirrored docs/ folder
            assert "# Informe Trimestral" in (expected_out / "docs" / "01_informe.md").read_text(encoding="utf-8")
            assert "Sensor Eco" in (expected_out / "docs" / "02_datos.md").read_text(encoding="utf-8")
            assert "Arquitectura Local" in (expected_out / "docs" / "03_slides.md").read_text(encoding="utf-8")
            assert "Hola Web" in (expected_out / "docs" / "04_web.md").read_text(encoding="utf-8")

            # Multimedia converted in mirrored media/ folder
            assert "Nodo Solar" in (expected_out / "media" / "diagrama.md").read_text(encoding="utf-8")
            wav_md = (expected_out / "media" / "audio_demo.md").read_text(encoding="utf-8")
            assert "audio_demo.wav" in wav_md
            assert "16000 Hz" in wav_md

            # 5. Verify item Markdown preview endpoint & Recent .md Quick-Look feed
            pdf_item = next(it for it in items if it["output_filename"] == "02_manual.md")
            item_md_res = await client.get(f"/api/folders/{batch['id']}/items/{pdf_item['id']}/markdown")
            assert item_md_res.status_code == 200
            assert "Pagina 1 del manual eco" in item_md_res.text

            recent = (await client.get("/api/recent-markdown?limit=20")).json()
            assert len(recent) >= 11
            assert any(r["output_relative_path"] == "docs/01_informe.md" and r["folder_name"] == "eco_carpeta" for r in recent)

            # 6. Verify ZIP download preserves eco_carpeta_md/... structure
            zip_res = await client.get(f"/api/folders/{batch['id']}/download-zip")
            assert zip_res.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zip_res.content)) as zf:
                names = set(zf.namelist())
                assert "eco_carpeta_md/01_intro.md" in names
                assert "eco_carpeta_md/docs/01_informe.md" in names
                assert "eco_carpeta_md/media/audio_demo.md" in names


@pytest.mark.asyncio
async def test_folder_batch_supports_ai_pool_and_browser_upload(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    pdf_path = _make_pdf(tmp_path / "src_pdf.pdf", ["Contenido para IA Pool."])

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Upload a virtual folder via browser fallback using AI_POOL mode (uses seeded mock AI provider)
            with pdf_path.open("rb") as pf:
                pdf_bytes = pf.read()

            res = await client.post(
                "/api/folders/upload",
                files=[
                    ("files", ("apuntes.md", b"# Apuntes Intactos\n", "text/markdown")),
                    ("files", ("tema1.pdf", pdf_bytes, "application/pdf")),
                ],
                data={
                    "folder_name": "curso_ia",
                    "relative_paths": ["curso_ia/apuntes.md", "curso_ia/unidad1/tema1.pdf"],
                    "processing_mode": "ai_pool",
                    "execution_mode": "pool",
                    "dpi": "110",
                },
            )
            assert res.status_code == 201
            batch = res.json()
            assert batch["folder_name"] == "curso_ia"
            assert batch["output_folder_path"].endswith("curso_ia_md")

            await app.state.runtime.folder_queue.wait_for_batch(batch["id"])

            detail = (await client.get(f"/api/folders/{batch['id']}")).json()
            assert detail["batch"]["status"] == "completed"
            assert detail["batch"]["copied_md_files"] == 1
            assert detail["batch"]["completed_files"] == 2

            out_root = Path(detail["batch"]["output_folder_path"])
            assert (out_root / "apuntes.md").read_text(encoding="utf-8") == "# Apuntes Intactos\n"
            tema1_md = (out_root / "unidad1" / "tema1.md").read_text(encoding="utf-8")
            assert "```plantuml" in tema1_md
