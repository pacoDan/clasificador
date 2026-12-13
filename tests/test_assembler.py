from __future__ import annotations

from pathlib import Path

from backend.models import PageRecord, PageStatus
from backend.pipeline.assembler import OrderedMarkdownAssembler, clean_page_markdown


def test_out_of_order_pages_assemble_in_exact_order(tmp_path: Path) -> None:
    # Simulate pages finishing completely out of order: 5, 2, 4, 1, 3
    completion_order = [5, 2, 4, 1, 3]
    pages = [
        PageRecord(
            job_id="job1",
            page_number=n,
            status=PageStatus.DONE,
            markdown_content=f"# Capitulo pagina {n}\n\nContenido de la pagina {n}.",
        )
        for n in completion_order
    ]

    output_md = tmp_path / "libro.md"
    result = OrderedMarkdownAssembler.write_document(output_md, pages, total_pages=5)

    assert output_md.exists()
    assert output_md.read_text(encoding="utf-8") == result

    positions = [result.index(f"<!-- page:{n} -->") for n in range(1, 6)]
    assert positions == sorted(positions), "Pages must be strictly ordered 1..5"


def test_live_assembly_with_pending_placeholders() -> None:
    pages = [
        PageRecord(job_id="j", page_number=1, status=PageStatus.DONE, markdown_content="Uno"),
        PageRecord(job_id="j", page_number=2, status=PageStatus.PROCESSING, markdown_content=""),
        PageRecord(job_id="j", page_number=3, status=PageStatus.DONE, markdown_content="Tres"),
    ]

    without_ph = OrderedMarkdownAssembler.assemble(pages, total_pages=3, include_placeholders=False)
    assert "<!-- page:1 -->" in without_ph
    assert "<!-- page:2 -->" not in without_ph
    assert "<!-- page:3 -->" in without_ph
    assert without_ph.index("<!-- page:1 -->") < without_ph.index("<!-- page:3 -->")

    with_ph = OrderedMarkdownAssembler.assemble(pages, total_pages=3, include_placeholders=True)
    assert with_ph.index("<!-- page:1 -->") < with_ph.index("<!-- page:2 -->") < with_ph.index("<!-- page:3 -->")
    assert "Procesando página 2/3" in with_ph


def test_clean_page_markdown_strips_outer_fence_only() -> None:
    raw = "```markdown\n## Titulo\n\n```plantuml\n@startuml\nA -> B\n@enduml\n```\n```"
    cleaned = clean_page_markdown(raw)
    assert cleaned.startswith("## Titulo")
    assert "```plantuml" in cleaned
    assert "@enduml" in cleaned
