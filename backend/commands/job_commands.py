from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from backend.adapters.source_adapters import get_ingestor_for_file
from backend.commands.base import Command
from backend.models import ExecutionMode, JobRecord, ProcessingMode
from backend.pipeline.assembler import OrderedMarkdownAssembler
from backend.pipeline.engine import PipelineEngine
from backend.storage import Storage


@dataclass(slots=True)
class StartDocumentJobCommand(Command[JobRecord]):
    """Validate source via DocumentSourceAdapter, pre-create slots 1..N, and launch pipeline."""

    storage: Storage
    engine: PipelineEngine
    job_id: str
    original_filename: str
    source_path: Path
    execution_mode: ExecutionMode
    dpi: int
    processing_mode: ProcessingMode = ProcessingMode.AI_POOL
    output_markdown_path: Path | None = None
    model_tier: str = "medium"
    routing_reason: str = ""
    name: str = "start_document_job"

    async def execute(self) -> JobRecord:
        ingestor = get_ingestor_for_file(self.source_path)
        total_pages = await asyncio.to_thread(ingestor.count_pages, self.source_path)
        if total_pages <= 0:
            raise ValueError("El documento no tiene páginas procesables.")

        job = await self.storage.create_job(
            job_id=self.job_id,
            original_filename=self.original_filename,
            source_path=self.source_path,
            source_type=ingestor.source_type,
            processing_mode=self.processing_mode,
            execution_mode=self.execution_mode,
            dpi=self.dpi,
            total_pages=total_pages,
            output_markdown_path=self.output_markdown_path,
            model_tier=self.model_tier,
            routing_reason=self.routing_reason,
        )
        self.engine.start_job(job.id)
        return job


@dataclass(slots=True)
class AssembleDocumentCommand(Command[str]):
    """Atomically assemble and persist <book>.md in strict ascending page order 1..N."""

    storage: Storage
    job_id: str
    name: str = "assemble_document"

    async def execute(self) -> str:
        job = await self.storage.get_job(self.job_id)
        if job is None:
            raise ValueError(f"Trabajo '{self.job_id}' no encontrado.")
        pages = await self.storage.list_pages(self.job_id)
        return await asyncio.to_thread(
            OrderedMarkdownAssembler.write_document,
            Path(job.output_markdown_path),
            pages,
            job.total_pages,
        )


@dataclass(slots=True)
class RetryPageCommand(Command[None]):
    """Re-process one specific page and re-assemble the ordered book Markdown."""

    engine: PipelineEngine
    job_id: str
    page_number: int
    name: str = "retry_page"

    async def execute(self) -> None:
        await self.engine.retry_page(self.job_id, self.page_number)


@dataclass(slots=True)
class CancelJobCommand(Command[bool]):
    """Cancel an active asynchronous job cleanly."""

    engine: PipelineEngine
    job_id: str
    name: str = "cancel_job"

    async def execute(self) -> bool:
        return await self.engine.cancel_job(self.job_id)
