from __future__ import annotations

import asyncio
import io
import os
import re
import shutil
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from backend.config import Settings
from backend.ingestors.registry import get_ingestor_for_file
from backend.local_engine import (
    MARKDOWN_EXTENSIONS,
    VISUAL_PIPELINE_EXTENSIONS,
    classify_file,
    convert_file_locally,
)
from backend.pipeline.routing import analyze_file_routing
from backend.models import (
    BatchItemStatus,
    BatchStatus,
    ExecutionMode,
    FolderBatchItemRecord,
    FolderBatchRecord,
    FolderScanItem,
    FolderScanResponse,
    ProcessingMode,
    utc_now_iso,
)
from backend.pipeline.engine import PipelineEngine
from backend.pipeline.events import EventBus
from backend.storage import Storage, write_text_atomic

IGNORED_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".pytest_cache",
        ".mypy_cache",
        ".idea",
        ".vscode",
        "$recycle.bin",
        "system volume information",
    }
)

_NATURAL_RE = re.compile(r"(\d+)")


def natural_sort_key(text: str) -> list[int | str]:
    """Sort 'tema_2.pdf' before 'tema_10.pdf' deterministically."""
    parts = _NATURAL_RE.split(text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def compute_default_output_folder(source_folder: Path) -> Path:
    resolved = source_folder.resolve()
    name = resolved.name or "carpeta"
    return resolved.parent / f"{name}_md"


def _make_preview_snippet(markdown: str, max_chars: int = 500) -> str:
    cleaned = re.sub(r"<!--\s*page:\d+\s*-->", "", markdown).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + "…"


@dataclass(slots=True)
class PlannedFolderFile:
    order_index: int
    relative_path: str
    source_path: Path
    output_relative_path: str
    output_path: Path
    original_filename: str
    output_filename: str
    file_category: str
    action: str  # "convert", "copy_md", "skip"
    size_bytes: int
    skip_reason: str | None = None
    model_tier: str = "medium"
    routing_reason: str = ""


def plan_folder_scan(
    source_folder: Path,
    output_folder: Path | None = None,
) -> tuple[FolderScanResponse, list[PlannedFolderFile], list[Path]]:
    """Scan a folder deterministically, compute mirrored `_md` destinations, and preserve `.md` files."""
    src_root = source_folder.resolve()
    if not src_root.exists() or not src_root.is_dir():
        raise ValueError(f"La carpeta '{source_folder}' no existe o no es un directorio válido.")

    out_root = output_folder.resolve() if output_folder else compute_default_output_folder(src_root)
    if out_root == src_root:
        raise ValueError("La carpeta de salida no puede ser exactamente igual a la carpeta de origen.")

    discovered_dirs: list[Path] = []
    # Collect files grouped by relative directory first so we can handle filename collisions cleanly
    files_by_rel_dir: dict[Path, list[Path]] = {}

    for current_dir_str, dirnames, filenames in os.walk(src_root):
        current_dir = Path(current_dir_str)
        # Filter out ignored/system dirs and prevent recursing into output folder if nested
        filtered_dirs: list[str] = []
        for d in sorted(dirnames, key=natural_sort_key):
            if d.lower() in IGNORED_DIR_NAMES:
                continue
            candidate = (current_dir / d).resolve()
            if candidate == out_root:
                continue
            filtered_dirs.append(d)
        dirnames[:] = filtered_dirs

        rel_dir = current_dir.relative_to(src_root)
        if rel_dir != Path("."):
            discovered_dirs.append(rel_dir)

        sorted_files = sorted(filenames, key=natural_sort_key)
        file_paths = [
            current_dir / fname
            for fname in sorted_files
            if not fname.startswith("~$") and fname != "Thumbs.db" and fname != ".DS_Store"
        ]
        if file_paths:
            files_by_rel_dir[rel_dir] = file_paths

    # Deterministic directory traversal order matching natural sort of path segments
    ordered_rel_dirs = sorted(
        files_by_rel_dir.keys(),
        key=lambda p: [natural_sort_key(part) for part in p.parts],
    )

    planned: list[PlannedFolderFile] = []
    scan_items: list[FolderScanItem] = []
    counts_by_category: dict[str, int] = {}
    convertible_files = 0
    markdown_files = 0
    skipped_files = 0
    order_index = 0

    for rel_dir in ordered_rel_dirs:
        dir_files = files_by_rel_dir[rel_dir]
        # Reserve existing .md filenames FIRST so original .md files are NEVER overwritten or renamed
        claimed_lower: set[str] = set()
        for fp in dir_files:
            if fp.suffix.lower() in MARKDOWN_EXTENSIONS:
                claimed_lower.add(fp.name.lower())

        for fp in dir_files:
            order_index += 1
            category = classify_file(fp)
            counts_by_category[category] = counts_by_category.get(category, 0) + 1
            rel_posix = fp.relative_to(src_root).as_posix()
            size_bytes = fp.stat().st_size if fp.exists() else 0
            decision = analyze_file_routing(fp, check_image_blur=True)

            if decision.should_skip:
                action = "skip"
                skipped_files += 1
                out_filename = ""
                out_rel = ""
                out_path = out_root / rel_dir / fp.name
                skip_reason = decision.skip_reason
            elif category == "markdown":
                action = "copy_md"
                markdown_files += 1
                out_filename = fp.name
                out_rel = (rel_dir / out_filename).as_posix() if rel_dir != Path(".") else out_filename
                out_path = out_root / rel_dir / out_filename
                skip_reason = None
            else:
                action = "convert"
                convertible_files += 1
                base_stem = fp.stem or fp.name
                candidate = f"{base_stem}.md"
                if candidate.lower() in claimed_lower:
                    ext_tag = fp.suffix.lstrip(".").lower() or "file"
                    candidate = f"{base_stem}__{ext_tag}.md"
                    suffix_n = 2
                    while candidate.lower() in claimed_lower:
                        candidate = f"{base_stem}__{ext_tag}_{suffix_n}.md"
                        suffix_n += 1
                claimed_lower.add(candidate.lower())
                out_filename = candidate
                out_rel = (rel_dir / out_filename).as_posix() if rel_dir != Path(".") else out_filename
                out_path = out_root / rel_dir / out_filename
                skip_reason = None

            planned.append(
                PlannedFolderFile(
                    order_index=order_index,
                    relative_path=rel_posix,
                    source_path=fp,
                    output_relative_path=out_rel,
                    output_path=out_path,
                    original_filename=fp.name,
                    output_filename=out_filename,
                    file_category=category,
                    action=action,
                    size_bytes=size_bytes,
                    skip_reason=skip_reason,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                )
            )
            scan_items.append(
                FolderScanItem(
                    order_index=order_index,
                    relative_path=rel_posix,
                    output_relative_path=out_rel,
                    original_filename=fp.name,
                    output_filename=out_filename,
                    file_category=category,
                    action=action,
                    size_bytes=size_bytes,
                    skip_reason=skip_reason,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                )
            )

    response = FolderScanResponse(
        folder_name=src_root.name,
        source_folder_path=str(src_root),
        output_folder_path=str(out_root),
        total_files=len(planned),
        convertible_files=convertible_files,
        markdown_files=markdown_files,
        skipped_files=skipped_files,
        counts_by_category=counts_by_category,
        items=scan_items,
    )
    return response, planned, discovered_dirs


class FolderBatchQueue:
    """Persistent ordered message queue for scanning and converting entire folders to `<name>_md`.

    Guarantees:
    - Exact mirrored folder hierarchy under `<folder_name>_md`.
    - Exact original base filename (`informe.pdf` -> `informe.md`).
    - Existing `.md` files are preserved untouched in the same relative path and order.
    - Every file is enqueued in deterministic `order_index` (`1..M`) through an async message queue.
    - Supports both 100% local PC processing (no API keys) and AI Pool (API keys) seamlessly.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        storage: Storage,
        engine: PipelineEngine,
        events: EventBus,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.engine = engine
        self.events = events
        self._active_tasks: dict[str, asyncio.Task[None]] = {}

    async def enqueue_local_folder(
        self,
        *,
        source_folder: Path,
        output_folder: Path | None = None,
        is_local_disk_output: bool = True,
        processing_mode: ProcessingMode = ProcessingMode.LOCAL,
        execution_mode: ExecutionMode = ExecutionMode.POOL,
        dpi: int = 160,
        local_ocr_enabled: bool = True,
        local_include_ascii: bool = True,
        queue_concurrency: int = 1,
    ) -> FolderBatchRecord:
        scan, planned, discovered_dirs = await asyncio.to_thread(
            plan_folder_scan, source_folder, output_folder
        )
        if scan.total_files == 0:
            raise ValueError(f"La carpeta '{source_folder}' no contiene archivos.")

        batch_id = uuid.uuid4().hex[:12]
        out_root = Path(scan.output_folder_path)

        # Mirror directory tree immediately (including empty subdirectories)
        await asyncio.to_thread(self._mirror_directories, out_root, discovered_dirs)

        now = utc_now_iso()
        records: list[FolderBatchItemRecord] = []
        for item in planned:
            initial_status = (
                BatchItemStatus.SKIPPED
                if item.action == "skip"
                else BatchItemStatus.QUEUED
            )
            records.append(
                FolderBatchItemRecord(
                    id=uuid.uuid4().hex[:12],
                    batch_id=batch_id,
                    order_index=item.order_index,
                    relative_path=item.relative_path,
                    source_path=str(item.source_path),
                    output_relative_path=item.output_relative_path,
                    output_path=str(item.output_path),
                    original_filename=item.original_filename,
                    output_filename=item.output_filename,
                    file_category=item.file_category,
                    status=initial_status,
                    skip_reason=item.skip_reason,
                    model_tier=item.model_tier,
                    routing_reason=item.routing_reason,
                    created_at=now,
                    updated_at=now,
                )
            )

        batch = await self.storage.create_folder_batch(
            batch_id=batch_id,
            folder_name=scan.folder_name,
            source_folder_path=scan.source_folder_path,
            output_folder_path=scan.output_folder_path,
            is_local_disk_output=is_local_disk_output,
            processing_mode=processing_mode,
            execution_mode=execution_mode,
            dpi=dpi,
            local_ocr_enabled=local_ocr_enabled,
            local_include_ascii=local_include_ascii,
            queue_concurrency=max(1, min(4, queue_concurrency)),
            items=records,
        )

        self._start_batch_task(batch.id)
        return batch

    @staticmethod
    def _mirror_directories(out_root: Path, rel_dirs: list[Path]) -> None:
        out_root.mkdir(parents=True, exist_ok=True)
        for rel_dir in rel_dirs:
            (out_root / rel_dir).mkdir(parents=True, exist_ok=True)

    def _start_batch_task(self, batch_id: str) -> asyncio.Task[None]:
        task = asyncio.create_task(self._run_batch(batch_id), name=f"batch-{batch_id}")
        self._active_tasks[batch_id] = task

        def _cleanup(_t: asyncio.Task[None]) -> None:
            self._active_tasks.pop(batch_id, None)

        task.add_done_callback(_cleanup)
        return task

    def active_batch_ids(self) -> set[str]:
        return {bid for bid, task in self._active_tasks.items() if not task.done()}

    async def wait_for_batch(self, batch_id: str) -> None:
        task = self._active_tasks.get(batch_id)
        if task is not None:
            await task

    async def cancel_batch(self, batch_id: str) -> bool:
        task = self._active_tasks.get(batch_id)
        if task is None or task.done():
            return False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return True

    async def shutdown(self) -> None:
        tasks = list(self._active_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_batch(self, batch_id: str) -> None:
        batch = await self.storage.get_folder_batch(batch_id)
        if batch is None:
            return

        await self.storage.update_batch_status(batch_id, BatchStatus.RUNNING)
        await self._emit_batch_event(batch_id, "batch_started")

        try:
            items = await self.storage.list_batch_items(batch_id)
            runnable = [it for it in items if it.status == BatchItemStatus.QUEUED]

            # Ordered in-process message queue fed strictly in order_index 1..M
            queue: asyncio.Queue[FolderBatchItemRecord | None] = asyncio.Queue()
            for item in runnable:
                await queue.put(item)

            worker_count = max(1, min(batch.queue_concurrency, max(1, len(runnable))))
            for _ in range(worker_count):
                await queue.put(None)

            workers = [
                asyncio.create_task(
                    self._consume_queue(batch=batch, queue=queue),
                    name=f"batch-worker-{batch_id}-{idx}",
                )
                for idx in range(worker_count)
            ]
            await asyncio.gather(*workers)

            refreshed = await self.storage.refresh_batch_counters(batch_id)
            if refreshed and refreshed.failed_files > 0:
                final_status = (
                    BatchStatus.COMPLETED_WITH_ERRORS
                    if refreshed.completed_files > 0
                    else BatchStatus.FAILED
                )
            else:
                final_status = BatchStatus.COMPLETED

            await self.storage.update_batch_status(batch_id, final_status, finished=True)
            await self._emit_batch_event(batch_id, "batch_completed")

        except asyncio.CancelledError:
            await self.storage.update_batch_status(
                batch_id,
                BatchStatus.CANCELLED,
                error_message="Lote cancelado por el usuario",
                finished=True,
            )
            await self._emit_batch_event(batch_id, "batch_cancelled")
            raise
        except Exception as exc:
            await self.storage.update_batch_status(
                batch_id,
                BatchStatus.FAILED,
                error_message=str(exc),
                finished=True,
            )
            await self._emit_batch_event(batch_id, "batch_failed")

    async def _consume_queue(
        self,
        *,
        batch: FolderBatchRecord,
        queue: asyncio.Queue[FolderBatchItemRecord | None],
    ) -> None:
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                return
            try:
                await self._process_item(batch=batch, item=item)
            finally:
                queue.task_done()

    async def retry_item(self, batch_id: str, item_id: str) -> FolderBatchItemRecord:
        batch = await self.storage.get_folder_batch(batch_id)
        if batch is None:
            raise ValueError(f"Lote '{batch_id}' no encontrado.")
        item = await self.storage.get_batch_item(item_id)
        if item is None or item.batch_id != batch_id:
            raise ValueError(f"Archivo '{item_id}' no encontrado en el lote.")

        await self._process_item(batch=batch, item=item)
        refreshed = await self.storage.refresh_batch_counters(batch_id)
        if refreshed and batch_id not in self._active_tasks:
            final_status = (
                BatchStatus.COMPLETED
                if refreshed.failed_files == 0
                else BatchStatus.COMPLETED_WITH_ERRORS
            )
            await self.storage.update_batch_status(batch_id, final_status, finished=True)
            await self._emit_batch_event(batch_id, "batch_updated")
        updated = await self.storage.get_batch_item(item_id)
        if updated is None:
            raise RuntimeError("No se pudo recuperar el elemento reprocesado.")
        return updated

    async def _process_item(
        self,
        *,
        batch: FolderBatchRecord,
        item: FolderBatchItemRecord,
    ) -> None:
        started = time.perf_counter()
        source_path = Path(item.source_path)
        output_path = Path(item.output_path)

        proc_item = await self.storage.update_batch_item(
            item.id,
            status=BatchItemStatus.PROCESSING,
            clear_error=True,
        )
        await self.events.publish(
            f"batch:{batch.id}",
            "item_processing",
            {"item": proc_item.model_dump() if proc_item else None},
        )

        try:
            if not source_path.exists():
                raise FileNotFoundError(f"No se encontró el archivo fuente: {source_path}")

            output_path.parent.mkdir(parents=True, exist_ok=True)
            linked_job_id: str | None = None

            # Evaluate intelligent routing & visual quality gate (GIF, Video, very blurry images -> skip)
            decision = await asyncio.to_thread(analyze_file_routing, source_path, check_image_blur=True)
            if decision.should_skip:
                duration_ms = int((time.perf_counter() - started) * 1000)
                skipped_item = await self.storage.update_batch_item(
                    item.id,
                    status=BatchItemStatus.SKIPPED,
                    skip_reason=decision.skip_reason or "Omitido por filtro de calidad/formato.",
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                    duration_ms=duration_ms,
                    clear_error=True,
                )
                refreshed_batch = await self.storage.refresh_batch_counters(batch.id)
                await self.events.publish(
                    f"batch:{batch.id}",
                    "item_completed",
                    {
                        "item": skipped_item.model_dump() if skipped_item else None,
                        "batch": refreshed_batch.model_dump() if refreshed_batch else None,
                    },
                )
                return

            effective_dpi = (
                max(batch.dpi, decision.recommended_dpi)
                if decision.tier.value == "best_cnn"
                else min(batch.dpi, decision.recommended_dpi)
                if decision.tier.value == "small"
                else batch.dpi
            )

            # 1. Existing Markdown files are preserved UNCHANGED in exact structure & order
            if item.file_category == "markdown":
                md_content = await asyncio.to_thread(self._copy_markdown_verbatim, source_path, output_path)
                duration_ms = int((time.perf_counter() - started) * 1000)
                done_item = await self.storage.update_batch_item(
                    item.id,
                    status=BatchItemStatus.COPIED_MD,
                    processor_label="Markdown original (sin cambios)",
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                    markdown_preview=_make_preview_snippet(md_content),
                    char_count=len(md_content),
                    duration_ms=duration_ms,
                    clear_error=True,
                    completed=True,
                )
            # 2. All visual formats (PDF, Images, Office .doc/.docx/.ppt/.pptx/.xls/.xlsx/.odt/.odp/.ods,
            #    eBooks, SVG) in AI_POOL mode go FIRST to PNG images -> THEN Vision AI -> Markdown
            elif (
                batch.processing_mode == ProcessingMode.AI_POOL
                and source_path.suffix.lower() in VISUAL_PIPELINE_EXTENSIONS
            ):
                md_content, linked_job_id, proc_label = await self._process_via_ai_pipeline(
                    batch=batch,
                    item=item,
                    source_path=source_path,
                    output_path=output_path,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                    dpi=effective_dpi,
                    tier_label=decision.tier_label,
                )
                duration_ms = int((time.perf_counter() - started) * 1000)
                done_item = await self.storage.update_batch_item(
                    item.id,
                    status=BatchItemStatus.DONE,
                    job_id=linked_job_id,
                    processor_label=proc_label,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                    markdown_preview=_make_preview_snippet(md_content),
                    char_count=len(md_content),
                    duration_ms=duration_ms,
                    clear_error=True,
                    completed=True,
                )
            # 3. Local PC processing (Images via Best CNN, PDFs/PPT via Medium, Word/Text via Small/Promoted)
            else:
                md_content, proc_label = await asyncio.to_thread(
                    convert_file_locally,
                    source_path,
                    enable_ocr=batch.local_ocr_enabled,
                    include_ascii=batch.local_include_ascii,
                    dpi=effective_dpi,
                    model_tier=decision.tier.value,
                )
                await asyncio.to_thread(write_text_atomic, output_path, md_content.rstrip() + "\n")
                duration_ms = int((time.perf_counter() - started) * 1000)
                full_label = (
                    proc_label
                    if decision.tier_label.lower() in proc_label.lower()
                    else f"{decision.tier_label} · {proc_label}"
                )
                done_item = await self.storage.update_batch_item(
                    item.id,
                    status=BatchItemStatus.DONE,
                    processor_label=full_label,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                    markdown_preview=_make_preview_snippet(md_content),
                    char_count=len(md_content),
                    duration_ms=duration_ms,
                    clear_error=True,
                    completed=True,
                )

            refreshed_batch = await self.storage.refresh_batch_counters(batch.id)
            payload = {
                "item": done_item.model_dump() if done_item else None,
                "batch": refreshed_batch.model_dump() if refreshed_batch else None,
            }
            await self.events.publish(f"batch:{batch.id}", "item_completed", payload)
            await self.events.publish("recent", "recent_markdown_added", payload)

        except Exception as exc:
            duration_ms = int((time.perf_counter() - started) * 1000)
            err_item = await self.storage.update_batch_item(
                item.id,
                status=BatchItemStatus.ERROR,
                duration_ms=duration_ms,
                error_message=str(exc),
            )
            refreshed_batch = await self.storage.refresh_batch_counters(batch.id)
            await self.events.publish(
                f"batch:{batch.id}",
                "item_error",
                {
                    "item": err_item.model_dump() if err_item else None,
                    "batch": refreshed_batch.model_dump() if refreshed_batch else None,
                },
            )

    @staticmethod
    def _copy_markdown_verbatim(source_path: Path, output_path: Path) -> str:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, output_path)
        return output_path.read_text(encoding="utf-8", errors="replace")

    async def _process_via_ai_pipeline(
        self,
        *,
        batch: FolderBatchRecord,
        item: FolderBatchItemRecord,
        source_path: Path,
        output_path: Path,
        model_tier: str = "medium",
        routing_reason: str = "",
        dpi: int | None = None,
        tier_label: str = "Modelo Medio",
    ) -> tuple[str, str, str]:
        ingestor = get_ingestor_for_file(source_path)
        total_pages = await asyncio.to_thread(ingestor.count_pages, source_path)
        if total_pages <= 0:
            raise ValueError(f"El archivo '{item.original_filename}' no tiene páginas procesables.")

        job_id = uuid.uuid4().hex[:12]
        job = await self.storage.create_job(
            job_id=job_id,
            original_filename=item.original_filename,
            source_path=source_path,
            source_type=ingestor.source_type,
            processing_mode=ProcessingMode.AI_POOL,
            execution_mode=batch.execution_mode,
            dpi=dpi or batch.dpi,
            total_pages=total_pages,
            model_tier=model_tier,
            routing_reason=routing_reason,
        )
        self.engine.start_job(job.id)
        await self.engine.wait_for_job(job.id)

        finished_job = await self.storage.get_job(job.id)
        if finished_job is None or finished_job.completed_pages == 0:
            err_msg = finished_job.error_message if finished_job else "Fallo en pipeline IA"
            if not err_msg:
                pages = await self.storage.list_pages(job.id)
                err_msg = next((p.error_message for p in pages if p.error_message), None)
            raise RuntimeError(err_msg or "No se pudo generar contenido Markdown con IA.")

        assembled_path = Path(finished_job.output_markdown_path)
        md_content = assembled_path.read_text(encoding="utf-8", errors="replace") if assembled_path.exists() else ""
        await asyncio.to_thread(write_text_atomic, output_path, md_content)
        proc_label = f"{tier_label} · IA Pool ({batch.execution_mode.value}) · Imágenes→MD"
        return md_content, job.id, proc_label

    async def _emit_batch_event(self, batch_id: str, event_type: str) -> None:
        batch = await self.storage.get_folder_batch(batch_id)
        if batch is not None:
            await self.events.publish(
                f"batch:{batch_id}",
                event_type,
                {"batch": batch.model_dump()},
            )

    @staticmethod
    def build_output_zip_bytes(output_folder: Path, archive_root_name: str) -> bytes:
        """Package the mirrored `<folder_name>_md` directory tree into a ZIP archive."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if output_folder.exists():
                for file_path in sorted(output_folder.rglob("*"), key=lambda p: natural_sort_key(str(p))):
                    if file_path.is_file():
                        rel = file_path.relative_to(output_folder).as_posix()
                        zf.write(file_path, arcname=f"{archive_root_name}/{rel}")
        return buf.getvalue()
