from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from pathlib import Path

from backend.ai.pool import AIProviderPool
from backend.ai.prompts import (
    SINGLE_PASS_SYSTEM_PROMPT,
    SPECIALIST_DIAGRAM_SYSTEM_PROMPT,
    SPECIALIST_OCR_SYSTEM_PROMPT,
    SPECIALIST_UNIFIER_SYSTEM_PROMPT,
    build_single_pass_user_prompt,
    build_unifier_user_prompt,
)
from backend.ai.providers import (
    AIProviderClient,
    ProviderPermanentError,
    ProviderRateLimitError,
    ProviderTransientError,
)
from backend.config import Settings
from backend.ingestors.base import PageAsset
from backend.ingestors.registry import get_ingestor_for_file
from backend.models import (
    AIProviderConfig,
    ExecutionMode,
    JobRecord,
    JobStatus,
    PageStatus,
    ProcessingMode,
    ProviderKind,
)
from backend.pipeline.assembler import OrderedMarkdownAssembler, clean_page_markdown
from backend.pipeline.events import EventBus
from backend.storage import Storage, write_text_atomic


class PipelineEngine:
    """In-process async producer-consumer engine (no external message broker required).

    - Producer streams PDF -> PNG pages into an in-process asyncio.Queue as soon as each page renders.
    - Workers (backed by AIProviderPool with 1..N API keys) process pages concurrently and out-of-order.
    - OrderedMarkdownAssembler persists page_XXXX.md and rebuilds <book>.md in strict 1..N order.
    - EventBus streams every page state change to the web UI immediately via SSE.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        storage: Storage,
        pool: AIProviderPool,
        client: AIProviderClient,
        events: EventBus,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.pool = pool
        self.client = client
        self.events = events
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._assemble_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def start_job(self, job_id: str) -> asyncio.Task[None]:
        task = asyncio.create_task(self._run_job(job_id), name=f"job-{job_id}")
        self._active_tasks[job_id] = task

        def _cleanup(_t: asyncio.Task[None]) -> None:
            self._active_tasks.pop(job_id, None)

        task.add_done_callback(_cleanup)
        return task

    def active_job_ids(self) -> set[str]:
        return {jid for jid, task in self._active_tasks.items() if not task.done()}

    async def wait_for_job(self, job_id: str) -> None:
        task = self._active_tasks.get(job_id)
        if task is not None:
            await task

    async def cancel_job(self, job_id: str) -> bool:
        task = self._active_tasks.get(job_id)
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

    async def _run_job(self, job_id: str) -> None:
        job = await self.storage.get_job(job_id)
        if job is None:
            return

        source_path = Path(job.source_path)
        pages_dir = self.storage.job_pages_dir(job_id)
        pages_dir.mkdir(parents=True, exist_ok=True)

        await self.storage.update_job_status(job_id, JobStatus.RUNNING)
        await self._emit_job_update(job_id, "job_started")

        try:
            ingestor = get_ingestor_for_file(source_path)
            queue: asyncio.Queue[PageAsset | None] = asyncio.Queue(
                maxsize=self.settings.queue_maxsize
            )

            # Spawn enough lightweight worker coroutines to saturate configured keys
            # and also absorb hot-added API keys mid-job.
            worker_count = max(
                1,
                min(
                    max(job.total_pages, 1),
                    max(self.pool.total_capacity(), 6),
                ),
            )

            producer_task = asyncio.create_task(
                self._produce_pages(
                    job=job,
                    ingestor=ingestor,
                    source_path=source_path,
                    pages_dir=pages_dir,
                    queue=queue,
                    worker_count=worker_count,
                ),
                name=f"producer-{job_id}",
            )
            worker_tasks = [
                asyncio.create_task(
                    self._consume_pages(job=job, queue=queue),
                    name=f"worker-{job_id}-{idx}",
                )
                for idx in range(worker_count)
            ]

            await asyncio.gather(producer_task, *worker_tasks)

            # Finalize ordered Markdown & job status
            refreshed = await self.storage.refresh_job_counters(job_id)
            await self._rebuild_document(job_id)

            job_error_summary: str | None = None
            if refreshed and refreshed.failed_pages > 0:
                final_status = (
                    JobStatus.COMPLETED_WITH_ERRORS
                    if refreshed.completed_pages > 0
                    else JobStatus.FAILED
                )
                pages_after = await self.storage.list_pages(job_id)
                first_err = next(
                    (p.error_message for p in pages_after if p.error_message),
                    None,
                )
                if first_err:
                    job_error_summary = first_err
            else:
                final_status = JobStatus.COMPLETED

            await self.storage.update_job_status(
                job_id,
                final_status,
                error_message=job_error_summary,
                finished=True,
            )
            await self._emit_job_update(job_id, "job_completed")
            finished_job = await self.storage.get_job(job_id)
            if finished_job and finished_job.completed_pages > 0:
                await self.events.publish(
                    "recent",
                    "recent_markdown_added",
                    {"job": finished_job.model_dump()},
                )

        except asyncio.CancelledError:
            await self.storage.update_job_status(
                job_id, JobStatus.CANCELLED, error_message="Cancelado por el usuario", finished=True
            )
            await self._emit_job_update(job_id, "job_cancelled")
            raise
        except Exception as exc:
            await self.storage.update_job_status(
                job_id, JobStatus.FAILED, error_message=str(exc), finished=True
            )
            await self._emit_job_update(job_id, "job_failed")

    async def _produce_pages(
        self,
        *,
        job: JobRecord,
        ingestor,
        source_path: Path,
        pages_dir: Path,
        queue: asyncio.Queue[PageAsset | None],
        worker_count: int,
    ) -> None:
        try:
            async for asset in ingestor.iter_pages(
                source_path,
                pages_dir,
                dpi=job.dpi,
                image_format=self.settings.pdf_image_format,
                render_workers=self.settings.pdf_render_workers,
            ):
                page_rec = await self.storage.update_page(
                    job.id,
                    asset.page_number,
                    status=PageStatus.QUEUED,
                    image_path=str(asset.image_path) if asset.image_path else None,
                    clear_error=True,
                )
                refreshed_job = await self.storage.refresh_job_counters(job.id)
                await self.events.publish(
                    job.id,
                    "page_rendered",
                    {
                        "page": page_rec.model_dump() if page_rec else None,
                        "job": refreshed_job.model_dump() if refreshed_job else None,
                    },
                )
                await queue.put(asset)
        finally:
            # Always send sentinel values so consumers terminate cleanly
            for _ in range(worker_count):
                await queue.put(None)

    async def _consume_pages(
        self,
        *,
        job: JobRecord,
        queue: asyncio.Queue[PageAsset | None],
    ) -> None:
        while True:
            asset = await queue.get()
            if asset is None:
                queue.task_done()
                return
            try:
                await self._process_single_page(job=job, asset=asset)
            finally:
                queue.task_done()

    async def retry_page(self, job_id: str, page_number: int) -> None:
        """Re-process one specific page and re-assemble the ordered book Markdown."""
        job = await self.storage.get_job(job_id)
        if job is None:
            raise ValueError(f"Job '{job_id}' no encontrado")
        page = await self.storage.get_page(job_id, page_number)
        if page is None:
            raise ValueError(f"Página {page_number} no encontrada")

        if page.image_path and Path(page.image_path).exists():
            image_path = Path(page.image_path)
            mime = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
            asset = PageAsset(
                page_number=page_number,
                image_path=image_path,
                mime_type=mime,
                width=0,
                height=0,
            )
        else:
            # Re-render the page if image was missing
            ingestor = get_ingestor_for_file(Path(job.source_path))
            pages_dir = self.storage.job_pages_dir(job_id)
            asset = None
            async for candidate in ingestor.iter_pages(
                Path(job.source_path),
                pages_dir,
                dpi=job.dpi,
                image_format=self.settings.pdf_image_format,
                render_workers=1,
            ):
                if candidate.page_number == page_number:
                    asset = candidate
                    break
            if asset is None:
                raise ValueError(f"No se pudo renderizar la página {page_number}")

        await self._process_single_page(job=job, asset=asset)
        refreshed = await self.storage.refresh_job_counters(job_id)
        if refreshed and job_id not in self._active_tasks:
            final_status = (
                JobStatus.COMPLETED
                if refreshed.failed_pages == 0 and refreshed.completed_pages == refreshed.total_pages
                else JobStatus.COMPLETED_WITH_ERRORS
            )
            await self.storage.update_job_status(job_id, final_status, finished=True)
            await self._emit_job_update(job_id, "job_updated")

    async def _process_single_page(self, *, job: JobRecord, asset: PageAsset) -> None:
        started = time.perf_counter()
        max_attempts = max(1, self.settings.default_max_retries)
        last_error: str = ""
        used_provider_label = ""
        used_model_label = ""

        page_rec = await self.storage.update_page(
            job.id,
            asset.page_number,
            status=PageStatus.PROCESSING,
            clear_error=True,
        )
        await self.events.publish(
            job.id,
            "page_processing",
            {"page": page_rec.model_dump() if page_rec else None},
        )

        failed_provider_ids: set[str] = set()

        for attempt in range(1, max_attempts + 1):
            try:
                if asset.precomputed_markdown is not None:
                    markdown = asset.precomputed_markdown
                    used_provider_label = asset.precomputed_provider or "Motor Local (PC)"
                    used_model_label = "local-direct"
                elif job.processing_mode == ProcessingMode.LOCAL:
                    markdown, used_provider_label, used_model_label = (
                        await self._run_local_pass(job=job, asset=asset)
                    )
                elif job.execution_mode == ExecutionMode.SPECIALIST_3AI:
                    markdown, used_provider_label, used_model_label = (
                        await self._run_specialist_3ai(
                            job=job,
                            asset=asset,
                            exclude_ids=failed_provider_ids,
                        )
                    )
                else:
                    markdown, used_provider_label, used_model_label = (
                        await self._run_single_pass(
                            job=job,
                            asset=asset,
                            exclude_ids=failed_provider_ids,
                        )
                    )

                cleaned = clean_page_markdown(markdown)
                md_path = self.storage.page_markdown_path(job.id, asset.page_number)
                await asyncio.to_thread(write_text_atomic, md_path, cleaned + "\n")

                duration_ms = int((time.perf_counter() - started) * 1000)
                done_page = await self.storage.update_page(
                    job.id,
                    asset.page_number,
                    status=PageStatus.DONE,
                    markdown_path=str(md_path),
                    markdown_content=cleaned,
                    provider_name=used_provider_label,
                    model_name=used_model_label,
                    attempts=attempt,
                    duration_ms=duration_ms,
                    clear_error=True,
                )
                refreshed_job = await self.storage.refresh_job_counters(job.id)
                await self._rebuild_document(job.id)

                await self.events.publish(
                    job.id,
                    "page_completed",
                    {
                        "page": done_page.model_dump() if done_page else None,
                        "job": refreshed_job.model_dump() if refreshed_job else None,
                    },
                )
                return

            except ProviderRateLimitError as exc:
                last_error = str(exc)
                if attempt < max_attempts:
                    await asyncio.sleep(min(2.0 * attempt, 8.0))
            except ProviderTransientError as exc:
                last_error = str(exc)
                if attempt < max_attempts:
                    await asyncio.sleep(min(1.5 * attempt, 6.0))
            except ProviderPermanentError as exc:
                last_error = str(exc)
                # Only retry if another enabled provider exists to fail over to
                if attempt >= max_attempts or self.pool.enabled_count() <= len(failed_provider_ids):
                    break
            except Exception as exc:
                last_error = str(exc)
                if attempt < max_attempts:
                    await asyncio.sleep(1.0 * attempt)

        duration_ms = int((time.perf_counter() - started) * 1000)
        err_page = await self.storage.update_page(
            job.id,
            asset.page_number,
            status=PageStatus.ERROR,
            attempts=max_attempts,
            duration_ms=duration_ms,
            error_message=last_error or "Error desconocido procesando la página",
        )
        refreshed_job = await self.storage.refresh_job_counters(job.id)
        await self.events.publish(
            job.id,
            "page_error",
            {
                "page": err_page.model_dump() if err_page else None,
                "job": refreshed_job.model_dump() if refreshed_job else None,
            },
        )

    async def _invoke_with_pool(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        image_path: Path | None,
        mime_type: str,
        page_asset: PageAsset,
        role_label: str,
        exclude_ids: set[str],
        prefer_distinct_from: set[str] | None = None,
        preferred_tier: str | None = None,
    ) -> tuple[str, AIProviderConfig]:
        provider = await self.pool.acquire(
            exclude_ids=exclude_ids,
            prefer_distinct_from=prefer_distinct_from,
            preferred_tier=preferred_tier,
        )
        try:
            text = await self.client.generate(
                provider,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                image_path=image_path,
                mime_type=mime_type,
                page_asset=page_asset,
                role_label=role_label,
            )
            await self.pool.release(provider.id)
            return text, provider
        except ProviderRateLimitError as exc:
            exclude_ids.add(provider.id)
            await self.pool.release(
                provider.id, had_error=True, cooldown_seconds=exc.retry_after_s
            )
            raise
        except ProviderTransientError:
            exclude_ids.add(provider.id)
            await self.pool.release(provider.id, had_error=True, cooldown_seconds=5.0)
            raise
        except ProviderPermanentError:
            exclude_ids.add(provider.id)
            await self.pool.release(provider.id, had_error=True, cooldown_seconds=30.0)
            raise
        except Exception:
            await self.pool.release(provider.id, had_error=True, cooldown_seconds=3.0)
            raise

    async def _run_local_pass(
        self,
        *,
        job: JobRecord,
        asset: PageAsset,
    ) -> tuple[str, str, str]:
        """Process one page 100% locally on PC without requiring any external API keys."""
        proc_cfg = await self.storage.get_processing_config()
        flags: list[str] = ["local-cpu"]
        if not proc_cfg.local_ocr_enabled:
            flags.append("no-ocr")
        if not proc_cfg.local_include_ascii:
            flags.append("no-ascii")
        local_provider = AIProviderConfig(
            id="local-pc-engine",
            name="Procesamiento Local (PC)",
            kind=ProviderKind.LOCAL,
            model=",".join(flags),
            max_concurrency=2,
            rpm_limit=0,
            enabled=True,
            priority=1,
        )
        text = await self.client.generate(
            local_provider,
            system_prompt="",
            user_prompt="",
            image_path=asset.image_path,
            mime_type=asset.mime_type,
            page_asset=asset,
            role_label="single",
        )
        tier_names = {
            "best_cnn": "Mejor CNN (Alto)",
            "medium": "Modelo Medio",
            "small": "Modelo Pequeño",
        }
        tier_lbl = tier_names.get(job.model_tier, "Local")
        engine_desc = "RapidOCR PP-OCRv4 CNN" if job.model_tier == "best_cnn" else "PyMuPDF4LLM + RapidOCR CNN"
        return text, f"Procesamiento Local ({tier_lbl})", engine_desc

    async def _run_single_pass(
        self,
        *,
        job: JobRecord,
        asset: PageAsset,
        exclude_ids: set[str],
    ) -> tuple[str, str, str]:
        text, provider = await self._invoke_with_pool(
            system_prompt=SINGLE_PASS_SYSTEM_PROMPT,
            user_prompt=build_single_pass_user_prompt(asset.page_number, job.total_pages),
            image_path=asset.image_path,
            mime_type=asset.mime_type,
            page_asset=asset,
            role_label="single",
            exclude_ids=exclude_ids,
            preferred_tier=job.model_tier,
        )
        return text, provider.name, provider.model

    async def _run_specialist_3ai(
        self,
        *,
        job: JobRecord,
        asset: PageAsset,
        exclude_ids: set[str],
    ) -> tuple[str, str, str]:
        """Delegate one page to 3 specialized AI passes (works with 3 AIs or gracefully with 1 AI)."""
        used_ids: set[str] = set()

        async def run_ocr() -> tuple[str, AIProviderConfig]:
            res = await self._invoke_with_pool(
                system_prompt=SPECIALIST_OCR_SYSTEM_PROMPT,
                user_prompt=f"Extrae todo el texto y estructura de la página {asset.page_number}/{job.total_pages}.",
                image_path=asset.image_path,
                mime_type=asset.mime_type,
                page_asset=asset,
                role_label="ocr",
                exclude_ids=exclude_ids,
                prefer_distinct_from=used_ids,
                preferred_tier=job.model_tier,
            )
            used_ids.add(res[1].id)
            return res

        async def run_diagrams() -> tuple[str, AIProviderConfig]:
            res = await self._invoke_with_pool(
                system_prompt=SPECIALIST_DIAGRAM_SYSTEM_PROMPT,
                user_prompt=f"Convierte todos los diagramas a PlantUML y demás gráficos/fotos a ASCII en la página {asset.page_number}/{job.total_pages}.",
                image_path=asset.image_path,
                mime_type=asset.mime_type,
                page_asset=asset,
                role_label="diagrams",
                exclude_ids=exclude_ids,
                prefer_distinct_from=used_ids,
                preferred_tier=job.model_tier,
            )
            used_ids.add(res[1].id)
            return res

        # Run OCR Specialist and Diagram/ASCII Specialist concurrently!
        (ocr_md, p_ocr), (diagrams_md, p_diag) = await asyncio.gather(
            run_ocr(), run_diagrams()
        )

        # Fast-path: if there are no visual elements, skip the 3rd unifier call to save latency & tokens
        if diagrams_md.strip().upper() == "SIN_GRAFICOS" and "[[VISUAL_" not in ocr_md:
            providers_used = " + ".join(dict.fromkeys([p_ocr.name, p_diag.name]))
            models_used = " + ".join(dict.fromkeys([p_ocr.model, p_diag.model]))
            return ocr_md, f"3-AI ({providers_used})", models_used

        unified_md, p_unify = await self._invoke_with_pool(
            system_prompt=SPECIALIST_UNIFIER_SYSTEM_PROMPT,
            user_prompt=build_unifier_user_prompt(ocr_md, diagrams_md, asset.page_number),
            image_path=None,  # Fast text-only merge call
            mime_type=asset.mime_type,
            page_asset=asset,
            role_label="unifier",
            exclude_ids=exclude_ids,
            prefer_distinct_from=used_ids,
        )
        providers_used = " -> ".join(dict.fromkeys([p_ocr.name, p_diag.name, p_unify.name]))
        models_used = " / ".join(dict.fromkeys([p_ocr.model, p_diag.model, p_unify.model]))
        return unified_md, f"3-AI ({providers_used})", models_used

    async def _rebuild_document(self, job_id: str) -> None:
        lock = self._assemble_locks[job_id]
        async with lock:
            job = await self.storage.get_job(job_id)
            if job is None:
                return
            pages = await self.storage.list_pages(job_id)
            await asyncio.to_thread(
                OrderedMarkdownAssembler.write_document,
                Path(job.output_markdown_path),
                pages,
                job.total_pages,
            )

    async def _emit_job_update(self, job_id: str, event_type: str) -> None:
        job = await self.storage.get_job(job_id)
        if job is not None:
            await self.events.publish(job_id, event_type, {"job": job.model_dump()})
