from __future__ import annotations

from pathlib import Path

import pymupdf
import httpx
import pytest

from backend.config import Settings
from backend.main import create_app


def _build_sample_pdf(path: Path, num_pages: int = 7) -> Path:
    doc = pymupdf.open()
    for i in range(1, num_pages + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 90), f"Libro Tecnico - Pagina {i} de {num_pages}", fontsize=18)
        page.insert_text(
            (72, 130),
            f"Contenido de prueba para validar orden exacto en pagina {i}.",
            fontsize=12,
        )
        # Draw a simple flowchart-like vector shape on odd pages
        if i % 2 == 1:
            shape = page.new_shape()
            shape.draw_rect(pymupdf.Rect(72, 180, 220, 230))
            shape.draw_line(pymupdf.Point(220, 205), pymupdf.Point(290, 205))
            shape.draw_rect(pymupdf.Rect(290, 180, 440, 230))
            shape.finish(color=(0, 0, 0), width=1.5)
            shape.commit()
    doc.save(str(path))
    doc.close()
    return path


@pytest.mark.asyncio
async def test_end_to_end_pdf_pool_and_3ai_modes(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        pdf_render_dpi=110,
        pdf_render_workers=3,
    )
    app = create_app(settings)

    pdf_path = _build_sample_pdf(tmp_path / "libro_arquitectura.pdf", num_pages=7)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Verify frontend & health
            root_res = await client.get("/")
            assert root_res.status_code == 200
            assert "Todos a MD" in root_res.text

            health = (await client.get("/api/health")).json()
            assert health["status"] == "ok"
            assert health["enabled_providers"] >= 1

            # 2. Add 2 extra mock providers so we test 3 parallel AIs!
            for idx in (2, 3):
                create_res = await client.post(
                    "/api/providers",
                    json={
                        "name": f"Mock Worker #{idx}",
                        "kind": "mock",
                        "model": f"mock-vision-v{idx}",
                        "api_key": "",
                        "base_url": "",
                        "max_concurrency": 2,
                        "rpm_limit": 0,
                        "enabled": True,
                        "priority": 10 + idx,
                    },
                )
                assert create_res.status_code == 201

            providers = (await client.get("/api/providers")).json()
            assert len(providers) == 3

            # 3. Upload 7-page PDF in POOL mode
            with pdf_path.open("rb") as f:
                job_res = await client.post(
                    "/api/jobs",
                    files={"file": ("libro_arquitectura.pdf", f, "application/pdf")},
                    data={"execution_mode": "pool", "dpi": "110"},
                )
            assert job_res.status_code == 201
            job = job_res.json()
            assert job["total_pages"] == 7
            assert job["output_filename"] == "libro_arquitectura.md"

            # Wait for async in-process pipeline to finish
            await app.state.runtime.engine.wait_for_job(job["id"])

            # 4. Verify ordered Markdown, per-page files, PlantUML, and ASCII
            detail = (await client.get(f"/api/jobs/{job['id']}")).json()
            assert detail["job"]["status"] == "completed"
            assert detail["job"]["completed_pages"] == 7
            assert detail["job"]["failed_pages"] == 0

            md_res = await client.get(f"/api/jobs/{job['id']}/markdown")
            assert md_res.status_code == 200
            full_md = md_res.text

            # Verify strict ascending order 1..7 in concatenated libro_arquitectura.md
            markers = [full_md.index(f"<!-- page:{n} -->") for n in range(1, 8)]
            assert markers == sorted(markers)
            assert "```plantuml" in full_md
            assert "@startuml" in full_md
            assert "```ascii" in full_md

            # Verify disk artifacts: page_0001.png..page_0007.png, page_0001.md..page_0007.md, libro_arquitectura.md
            job_dir = settings.jobs_dir / job["id"]
            assert (job_dir / "libro_arquitectura.md").exists()
            for n in range(1, 8):
                assert (job_dir / "pages" / f"page_{n:04d}.png").exists()
                assert (job_dir / "pages" / f"page_{n:04d}.md").exists()

            # Verify page PNG endpoint
            img_res = await client.get(f"/api/jobs/{job['id']}/pages/1/image")
            assert img_res.status_code == 200
            assert img_res.headers["content-type"].startswith("image/")

            # 5. Also test specialist_3ai mode on a 3-page PDF
            small_pdf = _build_sample_pdf(tmp_path / "notas_3ai.pdf", num_pages=3)
            with small_pdf.open("rb") as f:
                job3_res = await client.post(
                    "/api/jobs",
                    files={"file": ("notas_3ai.pdf", f, "application/pdf")},
                    data={"execution_mode": "specialist_3ai", "dpi": "110"},
                )
            assert job3_res.status_code == 201
            job3 = job3_res.json()
            await app.state.runtime.engine.wait_for_job(job3["id"])

            detail3 = (await client.get(f"/api/jobs/{job3['id']}")).json()
            assert detail3["job"]["status"] == "completed"
            assert detail3["job"]["completed_pages"] == 3
            assert all(p["provider_name"].startswith("3-AI") for p in detail3["pages"])
            md3 = detail3["assembled_markdown"]
            markers3 = [md3.index(f"<!-- page:{n} -->") for n in range(1, 4)]
            assert markers3 == sorted(markers3)
