from __future__ import annotations

from pathlib import Path

import docx
import httpx
import openpyxl
import pytest
from pptx import Presentation

from backend.config import Settings
from backend.local_engine import explain_skip_reason
from backend.main import create_app


def _make_docx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    d = docx.Document()
    d.add_heading("Plan Operativo", level=1)
    d.add_paragraph("Documento Word convertido primero a imagen y luego a Markdown.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Modulo"
    tbl.cell(0, 1).text = "Estado"
    tbl.cell(1, 0).text = "Visual"
    tbl.cell(1, 1).text = "Activo"
    d.save(str(path))
    return path


def _make_pptx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    slide1 = prs.slides.add_slide(prs.slide_layouts[1])
    slide1.shapes.title.text = "Diapositiva Uno"
    slide1.placeholders[1].text = "Flujo Office a Imagenes a MD."
    slide2 = prs.slides.add_slide(prs.slide_layouts[1])
    slide2.shapes.title.text = "Diapositiva Dos"
    slide2.placeholders[1].text = "Segunda diapositiva verificada."
    prs.save(str(path))
    return path


def _make_xlsx(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Metricas"
    ws.append(["Indicador", "Valor"])
    ws.append(["Precision", 99])
    wb.save(str(path))
    return path


@pytest.mark.asyncio
async def test_office_and_svg_render_to_images_first_then_md_in_ai_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Use fast deterministic Story renderer in CI/unit tests while still exercising full PDF->PNG->MD flow
    monkeypatch.setenv("TODOS_A_MD_DISABLE_OFFICE_COM", "1")
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    src_dir = tmp_path / "lote_multimedia"
    src_dir.mkdir()
    _make_docx(src_dir / "01_doc.docx")
    _make_pptx(src_dir / "02_slides.pptx")
    _make_xlsx(src_dir / "03_hoja.xlsx")
    (src_dir / "04_vector.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="120"><text x="10" y="60">Diagrama Vectorial</text></svg>',
        encoding="utf-8",
    )
    # Unsupported files that must be tracked as skipped with a clear summary reason
    (src_dir / "backup.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    (src_dir / "setup.exe").write_bytes(b"MZ" + b"\x00" * 32)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Scan reports skipped items with human-readable skip_reason
            scan = (
                await client.post("/api/folders/scan", json={"source_folder_path": str(src_dir)})
            ).json()
            assert scan["convertible_files"] == 4
            assert scan["skipped_files"] == 2
            skipped_scan = {it["original_filename"]: it for it in scan["items"] if it["action"] == "skip"}
            assert "comprimido" in skipped_scan["backup.zip"]["skip_reason"].lower()
            assert "binario" in skipped_scan["setup.exe"]["skip_reason"].lower()

            # 2. Process folder in AI_POOL mode -> DOCX, PPTX, XLSX, SVG all go Images -> MD!
            proc = await client.post(
                "/api/folders/process",
                json={
                    "source_folder_path": str(src_dir),
                    "processing_mode": "ai_pool",
                    "execution_mode": "pool",
                    "dpi": 110,
                    "queue_concurrency": 1,
                },
            )
            assert proc.status_code == 201
            batch = proc.json()
            await app.state.runtime.folder_queue.wait_for_batch(batch["id"])

            detail = (await client.get(f"/api/folders/{batch['id']}")).json()
            assert detail["batch"]["status"] == "completed"
            assert detail["batch"]["completed_files"] == 4
            assert detail["batch"]["skipped_files"] == 2
            assert detail["batch"]["failed_files"] == 0

            items_by_name = {it["original_filename"]: it for it in detail["items"]}
            for fname in ("01_doc.docx", "02_slides.pptx", "03_hoja.xlsx", "04_vector.svg"):
                it = items_by_name[fname]
                assert it["status"] == "done"
                assert "Imágenes→MD" in (it["processor_label"] or "")
                assert it["job_id"] is not None
                # Confirm a real PNG page image was rendered first for every visual file!
                img_res = await client.get(f"/api/jobs/{it['job_id']}/pages/1/image")
                assert img_res.status_code == 200
                assert img_res.headers["content-type"].startswith("image/")
                assert Path(it["output_path"]).exists()

            # Confirm PPTX had 2 slides -> 2 rendered PNG page images!
            pptx_job = (await client.get(f"/api/jobs/{items_by_name['02_slides.pptx']['job_id']}")).json()
            assert pptx_job["job"]["total_pages"] == 2
            assert len(pptx_job["pages"]) == 2
            assert all(p["image_path"] and Path(p["image_path"]).exists() for p in pptx_job["pages"])

            # Confirm skipped items persist skip_reason in batch detail
            assert items_by_name["backup.zip"]["status"] == "skipped"
            assert items_by_name["backup.zip"]["skip_reason"]
            assert items_by_name["setup.exe"]["status"] == "skipped"
            assert items_by_name["setup.exe"]["skip_reason"]

            # 3. Recent feed exposes source_path for path notification
            recent = (await client.get("/api/recent-markdown")).json()
            assert len(recent) >= 4
            assert all(r["source_path"] for r in recent)


@pytest.mark.asyncio
async def test_local_path_job_open_folder_and_clear_conversions_preserves_disk_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TODOS_A_MD_DISABLE_OFFICE_COM", "1")
    opened_paths: list[tuple[Path, bool]] = []

    import backend.main as main_mod

    def _fake_open(target: Path, *, select_file: bool = False) -> Path:
        opened_paths.append((target.resolve(), select_file))
        return target.resolve() if target.is_dir() else target.resolve().parent

    monkeypatch.setattr(main_mod, "_open_path_in_os", _fake_open)

    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    docs_folder = tmp_path / "mis_apuntes"
    docx_file = _make_docx(docs_folder / "resumen.docx")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Process single local file by exact path -> saves resumen.md right next to resumen.docx
            res_job = await client.post(
                "/api/jobs/local-path",
                json={
                    "source_file_path": str(docx_file),
                    "processing_mode": "local",
                    "dpi": 120,
                },
            )
            assert res_job.status_code == 201
            job = res_job.json()
            assert Path(job["source_path"]).resolve() == docx_file.resolve()
            expected_md = docs_folder / "resumen.md"
            assert Path(job["output_markdown_path"]).resolve() == expected_md.resolve()

            await app.state.runtime.engine.wait_for_job(job["id"])
            assert expected_md.exists()
            assert "# Plan Operativo" in expected_md.read_text(encoding="utf-8")

            # Verify PNG page image was also rendered for single-file Compare view
            img_res = await client.get(f"/api/jobs/{job['id']}/pages/1/image")
            assert img_res.status_code == 200

            # 2. Open folder endpoints for single job (both output & source)
            open_out = await client.post(f"/api/jobs/{job['id']}/open-folder?target=output")
            assert open_out.status_code == 200
            assert open_out.json()["opened"] is True
            open_src = await client.post(f"/api/jobs/{job['id']}/open-folder?target=source")
            assert open_src.status_code == 200
            assert open_src.json()["opened"] is True

            # 3. Also process a folder batch & verify open-source / open-output / item open-folder
            batch_res = await client.post(
                "/api/folders/process",
                json={
                    "source_folder_path": str(docs_folder),
                    "processing_mode": "local",
                    "dpi": 120,
                },
            )
            assert batch_res.status_code == 201
            batch = batch_res.json()
            await app.state.runtime.folder_queue.wait_for_batch(batch["id"])

            out_folder = Path(batch["output_folder_path"])
            assert out_folder.exists()

            r_src = await client.post(f"/api/folders/{batch['id']}/open-source")
            assert r_src.status_code == 200
            assert Path(r_src.json()["path"]).resolve() == docs_folder.resolve()

            r_out = await client.post(f"/api/folders/{batch['id']}/open-output")
            assert r_out.status_code == 200
            assert Path(r_out.json()["path"]).resolve() == out_folder.resolve()

            # 4. Clear old conversions -> empties UI lists, NEVER deletes user's _md folder or resumen.md!
            clear_res = await client.post("/api/conversions/clear", json={"scope": "all"})
            assert clear_res.status_code == 200
            stats = clear_res.json()
            assert stats["cleared_batches"] >= 1
            assert stats["cleared_jobs"] >= 1
            assert stats["kept_active_batches"] == 0
            assert stats["kept_active_jobs"] == 0

            assert (await client.get("/api/folders")).json() == []
            assert (await client.get("/api/jobs")).json() == []
            assert (await client.get("/api/recent-markdown")).json() == []

            # User's real converted files on disk are 100% preserved!
            assert expected_md.exists()
            assert out_folder.exists()
            assert (out_folder / "resumen.md").exists()


@pytest.mark.asyncio
async def test_gif_video_and_very_blurry_images_are_skipped_and_warned_in_unprocessed_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image, ImageDraw, ImageFilter

    monkeypatch.setenv("TODOS_A_MD_DISABLE_OFFICE_COM", "1")
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    app = create_app(settings)

    folder = tmp_path / "filtro_calidad"
    folder.mkdir()

    # 1. Sharp image -> SHOULD convert with best_cnn tier
    sharp_img = Image.new("RGB", (640, 200), "white")
    draw = ImageDraw.Draw(sharp_img)
    draw.rectangle([20, 20, 620, 180], outline="black", width=4)
    draw.text((40, 80), "IMAGEN NITIDA PARA MEJOR CNN 2026", fill="black")
    sharp_path = folder / "01_nitida.png"
    sharp_img.save(sharp_path, format="PNG")

    # 2. Very blurry image -> MUST be skipped and warned!
    blurry_path = folder / "02_muy_borrosa.png"
    sharp_img.filter(ImageFilter.GaussianBlur(radius=7)).save(blurry_path, format="PNG")

    # 3. GIF -> MUST be skipped and warned!
    gif_path = folder / "03_animacion.gif"
    sharp_img.save(gif_path, format="GIF")

    # 4. Video -> MUST be skipped and warned!
    video_path = folder / "04_clase.mp4"
    video_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

    # 5. Lightweight Word doc -> SHOULD convert with small tier
    word_path = _make_docx(folder / "05_nota_word.docx")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Scan preview already flags GIF, Video, and very blurry image as skipped!
            scan = (
                await client.post("/api/folders/scan", json={"source_folder_path": str(folder)})
            ).json()
            assert scan["convertible_files"] == 2
            assert scan["skipped_files"] == 3
            scan_by_name = {it["original_filename"]: it for it in scan["items"]}
            assert scan_by_name["01_nitida.png"]["model_tier"] == "best_cnn"
            assert scan_by_name["05_nota_word.docx"]["model_tier"] == "small"
            assert scan_by_name["02_muy_borrosa.png"]["action"] == "skip"
            assert "borrosa" in scan_by_name["02_muy_borrosa.png"]["skip_reason"].lower()
            assert scan_by_name["03_animacion.gif"]["action"] == "skip"
            assert "gif" in scan_by_name["03_animacion.gif"]["skip_reason"].lower()
            assert scan_by_name["04_clase.mp4"]["action"] == "skip"
            assert "video" in scan_by_name["04_clase.mp4"]["skip_reason"].lower()

            # Process batch -> only sharp image and Word become .md; GIF/video/blurry do NOT!
            proc = await client.post(
                "/api/folders/process",
                json={"source_folder_path": str(folder), "processing_mode": "local"},
            )
            assert proc.status_code == 201
            batch = proc.json()
            await app.state.runtime.folder_queue.wait_for_batch(batch["id"])

            detail = (await client.get(f"/api/folders/{batch['id']}")).json()
            assert detail["batch"]["completed_files"] == 2
            assert detail["batch"]["skipped_files"] == 3
            assert detail["batch"]["failed_files"] == 0

            out_root = Path(detail["batch"]["output_folder_path"])
            assert (out_root / "01_nitida.md").exists()
            assert (out_root / "05_nota_word.md").exists()
            assert not (out_root / "02_muy_borrosa.md").exists()
            assert not (out_root / "03_animacion.md").exists()
            assert not (out_root / "04_clase.md").exists()

            # Single-file endpoints also refuse GIF, Video, and very blurry image with clear warnings
            for bad_path, expected_word in (
                (gif_path, "gif"),
                (video_path, "video"),
                (blurry_path, "borrosa"),
            ):
                r = await client.post(
                    "/api/jobs/local-path",
                    json={"source_file_path": str(bad_path), "processing_mode": "local"},
                )
                assert r.status_code == 400
                assert expected_word in r.json()["detail"].lower()

            # Single-file lightweight Word gets model_tier="small"
            r_word = await client.post(
                "/api/jobs/local-path",
                json={"source_file_path": str(word_path), "processing_mode": "local"},
            )
            assert r_word.status_code == 201
            assert r_word.json()["model_tier"] == "small"
            await app.state.runtime.engine.wait_for_job(r_word.json()["id"])


@pytest.mark.asyncio
async def test_model_tier_routing_and_hd_word_promotion_and_pool_matching(tmp_path: Path) -> None:
    import io
    import pymupdf
    from PIL import Image

    from backend.ai.pool import AIProviderPool
    from backend.models import AIProviderConfig, ProviderKind
    from backend.pipeline.routing import ModelTier, analyze_file_routing

    # 1. Standard PDF -> MEDIUM; Standard PPTX -> MEDIUM; Lightweight Word -> SMALL
    pdf_path = tmp_path / "manual.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "PDF estandar de prueba")
    doc.save(str(pdf_path))
    doc.close()

    pptx_path = _make_pptx(tmp_path / "clase.pptx")
    light_word = _make_docx(tmp_path / "carta_ligera.docx")

    assert analyze_file_routing(pdf_path).tier == ModelTier.MEDIUM
    assert analyze_file_routing(pptx_path).tier == ModelTier.MEDIUM
    assert analyze_file_routing(light_word).tier == ModelTier.SMALL

    # 2. Word document with 4 embedded HD images (1600x900) -> auto-promoted SMALL -> MEDIUM!
    hd_word_medium = tmp_path / "word_con_hd.docx"
    d_hd = docx.Document()
    d_hd.add_heading("Documento con fotos HD", level=1)
    for i in range(4):
        buf = io.BytesIO()
        Image.new("RGB", (1600, 900), (40 * i + 20, 80, 140)).save(buf, format="PNG")
        buf.seek(0)
        d_hd.add_picture(buf)
    d_hd.save(str(hd_word_medium))

    dec_med = analyze_file_routing(hd_word_medium)
    assert dec_med.tier == ModelTier.MEDIUM
    assert dec_med.promoted is True
    assert dec_med.complexity.hd_images == 4
    assert "promovido" in dec_med.routing_reason.lower()

    # 3. Word document with 6+ embedded HD images -> auto-promoted SMALL -> BEST_CNN!
    hd_word_high = tmp_path / "word_muchas_hd.docx"
    d_hi = docx.Document()
    for i in range(6):
        buf = io.BytesIO()
        Image.new("RGB", (1920, 1080), (30 * i + 10, 110, 90)).save(buf, format="PNG")
        buf.seek(0)
        d_hi.add_picture(buf)
    d_hi.save(str(hd_word_high))

    dec_hi = analyze_file_routing(hd_word_high)
    assert dec_hi.tier == ModelTier.BEST_CNN
    assert dec_hi.promoted is True
    assert dec_hi.complexity.hd_images == 6

    # 4. AIProviderPool routes each tier to the matching model automatically
    pool = AIProviderPool()
    await pool.sync_providers(
        [
            AIProviderConfig(
                id="p-pro",
                name="Gemini Pro",
                kind=ProviderKind.GEMINI,
                model="gemini-2.5-pro",
                api_key="k1",
                priority=10,
            ),
            AIProviderConfig(
                id="p-flash",
                name="Gemini Flash",
                kind=ProviderKind.GEMINI,
                model="gemini-flash-latest",
                api_key="k2",
                priority=20,
            ),
            AIProviderConfig(
                id="p-lite",
                name="Gemini Lite",
                kind=ProviderKind.GEMINI,
                model="gemini-2.5-flash-lite",
                api_key="k3",
                priority=30,
            ),
        ]
    )

    p_img = await pool.acquire(preferred_tier=ModelTier.BEST_CNN.value)
    assert p_img.id == "p-pro"
    await pool.release(p_img.id)

    p_pdf = await pool.acquire(preferred_tier=ModelTier.MEDIUM.value)
    assert p_pdf.id == "p-flash"
    await pool.release(p_pdf.id)

    p_word = await pool.acquire(preferred_tier=ModelTier.SMALL.value)
    assert p_word.id == "p-lite"
    await pool.release(p_word.id)


def test_explain_skip_reason_covers_common_unprocessed_types() -> None:
    assert "gif" in explain_skip_reason(Path("meme.gif")).lower()
    assert "video" in explain_skip_reason(Path("grabacion.mp4")).lower()
    assert "comprimido" in explain_skip_reason(Path("a.zip")).lower()
    assert "binario" in explain_skip_reason(Path("app.exe")).lower()
    assert "base de datos" in explain_skip_reason(Path("data.sqlite")).lower()
    assert "sin extensión" in explain_skip_reason(Path("README_NOEXT")).lower()
    assert ".xyz" in explain_skip_reason(Path("custom.xyz")).lower()
