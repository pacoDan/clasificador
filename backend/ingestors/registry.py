from __future__ import annotations

from pathlib import Path

from backend.ingestors.base import BaseIngestor
from backend.ingestors.document_ingestor import DirectDocumentIngestor
from backend.ingestors.image_ingestor import ImageIngestor
from backend.ingestors.pdf_ingestor import PdfIngestor

_INGESTORS: list[BaseIngestor] = [
    PdfIngestor(),
    ImageIngestor(),
    DirectDocumentIngestor(),
]

_EXT_MAP: dict[str, BaseIngestor] = {
    ext.lower(): ingestor
    for ingestor in _INGESTORS
    for ext in ingestor.supported_extensions
}


def supported_extensions() -> tuple[str, ...]:
    return tuple(sorted(_EXT_MAP.keys()))


def get_ingestor_for_file(path: Path) -> BaseIngestor:
    ext = path.suffix.lower()
    ingestor = _EXT_MAP.get(ext)
    if ingestor is None:
        allowed = ", ".join(supported_extensions())
        raise ValueError(
            f"Formato '{ext}' no soportado todavía. Formatos soportados actualmente: {allowed}"
        )
    return ingestor
