from __future__ import annotations

from pathlib import Path

from backend.adapters.markdown_format import MarkdownDiagramNormalizer
from backend.models import PageRecord, PageStatus
from backend.storage import write_text_atomic


def clean_page_markdown(raw: str) -> str:
    """Normalize LLM Markdown output, PlantUML blocks, and ASCII art fences."""
    return MarkdownDiagramNormalizer.normalize(raw)


class OrderedMarkdownAssembler:
    """Concatenates per-page Markdown files in strict ascending order (1..N).

    Regardless of non-linear AI completion times (e.g., page 15 finishing before page 2),
    the output document ALWAYS preserves the exact page order of the source PDF.
    """

    @staticmethod
    def assemble(
        pages: list[PageRecord],
        total_pages: int,
        *,
        include_placeholders: bool = False,
    ) -> str:
        by_num = {page.page_number: page for page in pages}
        limit = max(total_pages, max(by_num.keys(), default=0))
        chunks: list[str] = []

        for page_num in range(1, limit + 1):
            page = by_num.get(page_num)
            if page and page.status == PageStatus.DONE and page.markdown_content.strip():
                body = clean_page_markdown(page.markdown_content)
                chunks.append(f"<!-- page:{page_num} -->\n\n{body}")
            elif include_placeholders:
                status_label = page.status.value if page else PageStatus.PENDING.value
                if page and page.status == PageStatus.ERROR:
                    detail = f" ({page.error_message})" if page.error_message else ""
                    chunks.append(
                        f"<!-- page:{page_num} -->\n\n"
                        f"> **Error en página {page_num}/{limit}**{detail}"
                    )
                else:
                    chunks.append(
                        f"<!-- page:{page_num} -->\n\n"
                        f"> *Procesando página {page_num}/{limit} ({status_label})...*"
                    )

        if not chunks:
            return ""
        return "\n\n---\n\n".join(chunks) + "\n"

    @classmethod
    def write_document(
        cls,
        output_path: Path,
        pages: list[PageRecord],
        total_pages: int,
    ) -> str:
        """Atomically write the strictly-ordered concatenated Markdown file to disk."""
        content = cls.assemble(pages, total_pages, include_placeholders=False)
        write_text_atomic(output_path, content)
        return content
