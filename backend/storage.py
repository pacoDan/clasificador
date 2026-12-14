from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import uuid
from pathlib import Path

import aiosqlite

from backend.config import Settings
from backend.local_engine import detect_local_capabilities
from backend.models import (
    AIProviderConfig,
    AIProviderCreate,
    AIProviderUpdate,
    BatchItemStatus,
    BatchStatus,
    ClientApiKeyCreated,
    ClientApiKeyPublic,
    ExecutionMode,
    FolderBatchItemRecord,
    FolderBatchRecord,
    JobRecord,
    JobStatus,
    PageRecord,
    PageStatus,
    ProcessingConfig,
    ProcessingConfigUpdate,
    ProcessingMode,
    ProviderKind,
    RecentMarkdownItem,
    utc_now_iso,
)


def sanitize_filename(name: str) -> str:
    cleaned = Path(name).name
    cleaned = re.sub(r"[^\w.\- ()]", "_", cleaned).strip()
    return cleaned or "documento.pdf"


def write_text_atomic(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to disk so readers never see partial content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


class Storage:
    """Async SQLite + filesystem persistence for jobs, ordered pages, and AI keys."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db_path = settings.db_path
        self.jobs_dir = settings.jobs_dir
        self.batches_dir = settings.batches_dir
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self.settings.ensure_dirs()
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._create_schema()
        await self.sync_env_providers()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Storage not initialized. Call await storage.init() first.")
        return self._conn

    async def _create_schema(self) -> None:
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ai_providers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                model TEXT NOT NULL,
                api_key TEXT NOT NULL DEFAULT '',
                base_url TEXT NOT NULL DEFAULT '',
                max_concurrency INTEGER NOT NULL DEFAULT 2,
                rpm_limit INTEGER NOT NULL DEFAULT 60,
                enabled INTEGER NOT NULL DEFAULT 1,
                priority INTEGER NOT NULL DEFAULT 10,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                original_filename TEXT NOT NULL,
                output_filename TEXT NOT NULL,
                source_path TEXT NOT NULL,
                output_markdown_path TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'pdf',
                processing_mode TEXT NOT NULL DEFAULT 'ai_pool',
                execution_mode TEXT NOT NULL DEFAULT 'pool',
                model_tier TEXT NOT NULL DEFAULT 'medium',
                routing_reason TEXT NOT NULL DEFAULT '',
                dpi INTEGER NOT NULL DEFAULT 160,
                total_pages INTEGER NOT NULL DEFAULT 0,
                rendered_pages INTEGER NOT NULL DEFAULT 0,
                completed_pages INTEGER NOT NULL DEFAULT 0,
                failed_pages INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS pages (
                job_id TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                image_path TEXT,
                markdown_path TEXT,
                markdown_content TEXT NOT NULL DEFAULT '',
                provider_name TEXT,
                model_name TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER,
                error_message TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (job_id, page_number),
                FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS client_api_keys (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS folder_batches (
                id TEXT PRIMARY KEY,
                folder_name TEXT NOT NULL,
                source_folder_path TEXT NOT NULL,
                output_folder_path TEXT NOT NULL,
                is_local_disk_output INTEGER NOT NULL DEFAULT 1,
                processing_mode TEXT NOT NULL DEFAULT 'local',
                execution_mode TEXT NOT NULL DEFAULT 'pool',
                dpi INTEGER NOT NULL DEFAULT 160,
                local_ocr_enabled INTEGER NOT NULL DEFAULT 1,
                local_include_ascii INTEGER NOT NULL DEFAULT 1,
                queue_concurrency INTEGER NOT NULL DEFAULT 1,
                total_files INTEGER NOT NULL DEFAULT 0,
                completed_files INTEGER NOT NULL DEFAULT 0,
                copied_md_files INTEGER NOT NULL DEFAULT 0,
                failed_files INTEGER NOT NULL DEFAULT 0,
                skipped_files INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS folder_batch_items (
                id TEXT PRIMARY KEY,
                batch_id TEXT NOT NULL,
                order_index INTEGER NOT NULL,
                relative_path TEXT NOT NULL,
                source_path TEXT NOT NULL,
                output_relative_path TEXT NOT NULL,
                output_path TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                output_filename TEXT NOT NULL,
                file_category TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                job_id TEXT,
                processor_label TEXT,
                markdown_preview TEXT NOT NULL DEFAULT '',
                char_count INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER,
                error_message TEXT,
                skip_reason TEXT,
                model_tier TEXT NOT NULL DEFAULT 'medium',
                routing_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY (batch_id) REFERENCES folder_batches(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_pages_job_status ON pages(job_id, status);
            CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_batches_created ON folder_batches(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_batch_items_order ON folder_batch_items(batch_id, order_index ASC);
            CREATE INDEX IF NOT EXISTS idx_batch_items_completed ON folder_batch_items(completed_at DESC);
            """
        )
        # Safe schema migration for pre-existing todos_a_md.db files missing processing_mode
        cursor = await self.conn.execute("PRAGMA table_info(jobs)")
        cols = {row["name"] for row in await cursor.fetchall()}
        if "processing_mode" not in cols:
            await self.conn.execute(
                "ALTER TABLE jobs ADD COLUMN processing_mode TEXT NOT NULL DEFAULT 'ai_pool'"
            )
        if "model_tier" not in cols:
            await self.conn.execute(
                "ALTER TABLE jobs ADD COLUMN model_tier TEXT NOT NULL DEFAULT 'medium'"
            )
        if "routing_reason" not in cols:
            await self.conn.execute(
                "ALTER TABLE jobs ADD COLUMN routing_reason TEXT NOT NULL DEFAULT ''"
            )
        cursor_bi = await self.conn.execute("PRAGMA table_info(folder_batch_items)")
        bi_cols = {row["name"] for row in await cursor_bi.fetchall()}
        if "skip_reason" not in bi_cols:
            await self.conn.execute(
                "ALTER TABLE folder_batch_items ADD COLUMN skip_reason TEXT"
            )
        if "model_tier" not in bi_cols:
            await self.conn.execute(
                "ALTER TABLE folder_batch_items ADD COLUMN model_tier TEXT NOT NULL DEFAULT 'medium'"
            )
        if "routing_reason" not in bi_cols:
            await self.conn.execute(
                "ALTER TABLE folder_batch_items ADD COLUMN routing_reason TEXT NOT NULL DEFAULT ''"
            )
        await self.conn.commit()

    @staticmethod
    def _clean_provider_api_key(kind: ProviderKind, raw_key: str) -> str:
        cleaned = (raw_key or "").strip().strip('"').strip("'").strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        if kind in {ProviderKind.GEMINI, ProviderKind.OPENAI_COMPATIBLE, ProviderKind.ANTHROPIC}:
            if cleaned.startswith("tmd_"):
                raise ValueError(
                    "La clave ingresada comienza con 'tmd_', que corresponde a una Client API Key "
                    "interna de Todos a MD (para vistas externas), no a una API key de proveedor de IA "
                    "(Gemini, OpenAI, OpenRouter, Groq o Anthropic)."
                )
        return cleaned

    async def sync_env_providers(
        self,
        settings: Settings | None = None,
        *,
        reenable_existing: bool = False,
    ) -> dict[str, int]:
        """Synchronize AI providers declared in `.env` / environment into SQLite.

        Unlike one-time seeding, this always reconciles `.env` keys even if the
        database already existed (for example with Mock Vision AI or older keys),
        without duplicating existing providers or overwriting unrelated manual entries.
        """
        cfg = settings or self.settings
        env_specs = cfg.configured_env_providers()
        existing = await self.list_providers()

        stats = {
            "env_keys_found": len(env_specs),
            "created": 0,
            "updated": 0,
            "unchanged": 0,
            "mock_disabled": 0,
        }

        if env_specs:
            by_kind_and_key: dict[tuple[ProviderKind, str], AIProviderConfig] = {
                (p.kind, p.api_key): p for p in existing if p.api_key
            }
            by_name_and_kind: dict[tuple[str, ProviderKind], AIProviderConfig] = {
                (p.name, p.kind): p for p in existing
            }
            matched_ids: set[str] = set()

            for spec in env_specs:
                try:
                    clean_key = self._clean_provider_api_key(spec.kind, spec.api_key)
                except ValueError:
                    continue

                match = by_kind_and_key.get((spec.kind, clean_key))
                if match is not None:
                    matched_ids.add(match.id)
                    is_env_managed = (
                        match.name.endswith("(.env)")
                        or match.name in {spec.name, spec.legacy_name}
                    )
                    patch: dict[str, object] = {}
                    if is_env_managed:
                        if match.name != spec.name:
                            patch["name"] = spec.name
                        if match.model != spec.model:
                            patch["model"] = spec.model
                        if match.base_url != spec.base_url:
                            patch["base_url"] = spec.base_url
                        if reenable_existing and not match.enabled:
                            patch["enabled"] = True
                    elif reenable_existing and not match.enabled:
                        patch["enabled"] = True

                    if patch:
                        await self.update_provider(match.id, AIProviderUpdate(**patch))
                        stats["updated"] += 1
                    else:
                        stats["unchanged"] += 1
                    continue

                slot_match = (
                    by_name_and_kind.get((spec.name, spec.kind))
                    or by_name_and_kind.get((spec.legacy_name, spec.kind))
                )
                if slot_match is not None and slot_match.id not in matched_ids:
                    matched_ids.add(slot_match.id)
                    await self.update_provider(
                        slot_match.id,
                        AIProviderUpdate(
                            name=spec.name,
                            model=spec.model,
                            api_key=clean_key,
                            base_url=spec.base_url,
                            enabled=True,
                        ),
                    )
                    stats["updated"] += 1
                    continue

                created = await self.create_provider(
                    AIProviderCreate(
                        name=spec.name,
                        kind=spec.kind,
                        model=spec.model,
                        api_key=clean_key,
                        base_url=spec.base_url,
                        max_concurrency=spec.max_concurrency,
                        rpm_limit=spec.rpm_limit,
                        enabled=True,
                        priority=spec.priority,
                    )
                )
                matched_ids.add(created.id)
                by_kind_and_key[(created.kind, created.api_key)] = created
                by_name_and_kind[(created.name, created.kind)] = created
                stats["created"] += 1

            # When real `.env` keys are active, disable the default demo Mock provider
            # so requests are routed to the user's real API keys.
            for prov in existing:
                if (
                    prov.kind == ProviderKind.MOCK
                    and prov.enabled
                    and prov.name == "Mock Vision AI (Demo Local)"
                ):
                    await self.update_provider(prov.id, AIProviderUpdate(enabled=False))
                    stats["mock_disabled"] += 1

            return stats

        if not existing:
            # Seed a local zero-cost mock provider so the system works out of the box
            # before the user adds real Gemini / OpenAI / OpenRouter / Anthropic keys.
            await self.create_provider(
                AIProviderCreate(
                    name="Mock Vision AI (Demo Local)",
                    kind=ProviderKind.MOCK,
                    model="mock-vision-plantuml-v1",
                    api_key="",
                    base_url="",
                    max_concurrency=3,
                    rpm_limit=0,
                    enabled=True,
                    priority=99,
                )
            )
            stats["created"] += 1

        return stats

    # ── Job paths ──────────────────────────────────────────────────────────────

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_dir / job_id

    def job_source_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "source"

    def job_pages_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "pages"

    def page_markdown_path(self, job_id: str, page_number: int) -> Path:
        return self.job_pages_dir(job_id) / f"page_{page_number:04d}.md"

    # ── AI Providers CRUD ──────────────────────────────────────────────────────

    async def list_providers(self) -> list[AIProviderConfig]:
        cursor = await self.conn.execute(
            "SELECT * FROM ai_providers ORDER BY priority ASC, created_at ASC"
        )
        rows = await cursor.fetchall()
        return [self._row_to_provider(row) for row in rows]

    async def get_provider(self, provider_id: str) -> AIProviderConfig | None:
        cursor = await self.conn.execute(
            "SELECT * FROM ai_providers WHERE id = ?", (provider_id,)
        )
        row = await cursor.fetchone()
        return self._row_to_provider(row) if row else None

    async def create_provider(self, payload: AIProviderCreate) -> AIProviderConfig:
        clean_key = self._clean_provider_api_key(payload.kind, payload.api_key)
        provider = AIProviderConfig(
            id=uuid.uuid4().hex[:12],
            name=payload.name.strip(),
            kind=payload.kind,
            model=payload.model.strip(),
            api_key=clean_key,
            base_url=payload.base_url.strip(),
            max_concurrency=payload.max_concurrency,
            rpm_limit=payload.rpm_limit,
            enabled=payload.enabled,
            priority=payload.priority,
            created_at=utc_now_iso(),
        )
        await self.conn.execute(
            """
            INSERT INTO ai_providers
                (id, name, kind, model, api_key, base_url, max_concurrency, rpm_limit, enabled, priority, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                provider.id,
                provider.name,
                provider.kind.value,
                provider.model,
                provider.api_key,
                provider.base_url,
                provider.max_concurrency,
                provider.rpm_limit,
                1 if provider.enabled else 0,
                provider.priority,
                provider.created_at,
            ),
        )
        await self.conn.commit()
        return provider

    async def update_provider(
        self, provider_id: str, payload: AIProviderUpdate
    ) -> AIProviderConfig | None:
        current = await self.get_provider(provider_id)
        if current is None:
            return None

        updates = payload.model_dump(exclude_unset=True)
        target_kind = ProviderKind(updates.get("kind", current.kind))
        # Keep existing API key if UI sends empty/None during an edit that didn't touch key
        if "api_key" in updates:
            raw_key = updates["api_key"]
            if raw_key is None or str(raw_key).strip() == "":
                if target_kind not in {ProviderKind.MOCK, ProviderKind.LOCAL}:
                    updates.pop("api_key", None)
                else:
                    updates["api_key"] = ""
            else:
                updates["api_key"] = self._clean_provider_api_key(target_kind, str(raw_key))
        for str_field in ("name", "model", "base_url"):
            if str_field in updates and updates[str_field] is not None:
                updates[str_field] = str(updates[str_field]).strip()

        updated_data = current.model_dump()
        updated_data.update(updates)
        updated = AIProviderConfig(**updated_data)

        await self.conn.execute(
            """
            UPDATE ai_providers
            SET name = ?, kind = ?, model = ?, api_key = ?, base_url = ?,
                max_concurrency = ?, rpm_limit = ?, enabled = ?, priority = ?
            WHERE id = ?
            """,
            (
                updated.name,
                updated.kind.value,
                updated.model,
                updated.api_key,
                updated.base_url,
                updated.max_concurrency,
                updated.rpm_limit,
                1 if updated.enabled else 0,
                updated.priority,
                updated.id,
            ),
        )
        await self.conn.commit()
        return updated

    async def delete_provider(self, provider_id: str) -> bool:
        cursor = await self.conn.execute(
            "DELETE FROM ai_providers WHERE id = ?", (provider_id,)
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    def _row_to_provider(self, row: aiosqlite.Row) -> AIProviderConfig:
        return AIProviderConfig(
            id=row["id"],
            name=row["name"],
            kind=ProviderKind(row["kind"]),
            model=row["model"],
            api_key=row["api_key"],
            base_url=row["base_url"],
            max_concurrency=row["max_concurrency"],
            rpm_limit=row["rpm_limit"],
            enabled=bool(row["enabled"]),
            priority=row["priority"],
            created_at=row["created_at"],
        )

    # ── Jobs & Pages CRUD ──────────────────────────────────────────────────────

    async def create_job(
        self,
        *,
        job_id: str,
        original_filename: str,
        source_path: Path,
        source_type: str,
        execution_mode: ExecutionMode,
        dpi: int,
        total_pages: int,
        processing_mode: ProcessingMode = ProcessingMode.AI_POOL,
        output_markdown_path: Path | None = None,
        model_tier: str = "medium",
        routing_reason: str = "",
    ) -> JobRecord:
        stem = Path(original_filename).stem or "documento"
        if output_markdown_path is not None:
            output_md_path = output_markdown_path
            output_filename = output_md_path.name
        else:
            output_filename = f"{stem}.md"
            output_md_path = self.job_dir(job_id) / output_filename
        now = utc_now_iso()

        job = JobRecord(
            id=job_id,
            original_filename=original_filename,
            output_filename=output_filename,
            source_path=str(source_path),
            output_markdown_path=str(output_md_path),
            source_type=source_type,
            processing_mode=processing_mode,
            execution_mode=execution_mode,
            model_tier=model_tier,
            routing_reason=routing_reason,
            dpi=dpi,
            total_pages=total_pages,
            status=JobStatus.QUEUED,
            created_at=now,
            updated_at=now,
        )

        await self.conn.execute(
            """
            INSERT INTO jobs (
                id, original_filename, output_filename, source_path, output_markdown_path,
                source_type, processing_mode, execution_mode, model_tier, routing_reason, dpi, total_pages, rendered_pages,
                completed_pages, failed_pages, status, error_message,
                created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL, ?, ?, NULL)
            """,
            (
                job.id,
                job.original_filename,
                job.output_filename,
                job.source_path,
                job.output_markdown_path,
                job.source_type,
                job.processing_mode.value,
                job.execution_mode.value,
                job.model_tier,
                job.routing_reason,
                job.dpi,
                job.total_pages,
                job.status.value,
                job.created_at,
                job.updated_at,
            ),
        )

        # Pre-create ordered slots 1..N immediately so UI and assembler always preserve page order
        if total_pages > 0:
            await self.conn.executemany(
                """
                INSERT INTO pages (
                    job_id, page_number, status, markdown_content, attempts, updated_at
                ) VALUES (?, ?, ?, '', 0, ?)
                """,
                [(job_id, page_num, PageStatus.PENDING.value, now) for page_num in range(1, total_pages + 1)],
            )

        await self.conn.commit()
        return job

    async def list_jobs(self, limit: int = 50) -> list[JobRecord]:
        cursor = await self.conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_job(row) for row in rows]

    async def get_job(self, job_id: str) -> JobRecord | None:
        cursor = await self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        return self._row_to_job(row) if row else None

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        error_message: str | None = None,
        finished: bool = False,
    ) -> JobRecord | None:
        now = utc_now_iso()
        finished_at = now if finished else None
        if finished:
            await self.conn.execute(
                """
                UPDATE jobs
                SET status = ?, error_message = ?, updated_at = ?, finished_at = ?
                WHERE id = ?
                """,
                (status.value, error_message, now, finished_at, job_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE jobs
                SET status = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (status.value, error_message, now, job_id),
            )
        await self.conn.commit()
        return await self.get_job(job_id)

    async def refresh_job_counters(self, job_id: str) -> JobRecord | None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            UPDATE jobs
            SET
                rendered_pages = (
                    SELECT COUNT(*) FROM pages
                    WHERE job_id = ? AND image_path IS NOT NULL
                ),
                completed_pages = (
                    SELECT COUNT(*) FROM pages
                    WHERE job_id = ? AND status = 'done'
                ),
                failed_pages = (
                    SELECT COUNT(*) FROM pages
                    WHERE job_id = ? AND status = 'error'
                ),
                updated_at = ?
            WHERE id = ?
            """,
            (job_id, job_id, job_id, now, job_id),
        )
        await self.conn.commit()
        return await self.get_job(job_id)

    async def list_pages(self, job_id: str) -> list[PageRecord]:
        cursor = await self.conn.execute(
            "SELECT * FROM pages WHERE job_id = ? ORDER BY page_number ASC",
            (job_id,),
        )
        rows = await cursor.fetchall()
        return [self._row_to_page(row) for row in rows]

    async def get_page(self, job_id: str, page_number: int) -> PageRecord | None:
        cursor = await self.conn.execute(
            "SELECT * FROM pages WHERE job_id = ? AND page_number = ?",
            (job_id, page_number),
        )
        row = await cursor.fetchone()
        return self._row_to_page(row) if row else None

    async def update_page(
        self,
        job_id: str,
        page_number: int,
        *,
        status: PageStatus | None = None,
        image_path: str | None = None,
        markdown_path: str | None = None,
        markdown_content: str | None = None,
        provider_name: str | None = None,
        model_name: str | None = None,
        attempts: int | None = None,
        duration_ms: int | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
    ) -> PageRecord | None:
        fields: list[str] = ["updated_at = ?"]
        values: list[object] = [utc_now_iso()]

        if status is not None:
            fields.append("status = ?")
            values.append(status.value)
        if image_path is not None:
            fields.append("image_path = ?")
            values.append(image_path)
        if markdown_path is not None:
            fields.append("markdown_path = ?")
            values.append(markdown_path)
        if markdown_content is not None:
            fields.append("markdown_content = ?")
            values.append(markdown_content)
        if provider_name is not None:
            fields.append("provider_name = ?")
            values.append(provider_name)
        if model_name is not None:
            fields.append("model_name = ?")
            values.append(model_name)
        if attempts is not None:
            fields.append("attempts = ?")
            values.append(attempts)
        if duration_ms is not None:
            fields.append("duration_ms = ?")
            values.append(duration_ms)
        if clear_error:
            fields.append("error_message = NULL")
        elif error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)

        values.extend([job_id, page_number])
        await self.conn.execute(
            f"UPDATE pages SET {', '.join(fields)} WHERE job_id = ? AND page_number = ?",
            values,
        )
        await self.conn.commit()
        return await self.get_page(job_id, page_number)

    def _row_to_job(self, row: aiosqlite.Row) -> JobRecord:
        keys = row.keys()
        raw_pm = row["processing_mode"] if "processing_mode" in keys else "ai_pool"
        return JobRecord(
            id=row["id"],
            original_filename=row["original_filename"],
            output_filename=row["output_filename"],
            source_path=row["source_path"],
            output_markdown_path=row["output_markdown_path"],
            source_type=row["source_type"],
            processing_mode=ProcessingMode(raw_pm or "ai_pool"),
            execution_mode=ExecutionMode(row["execution_mode"]),
            model_tier=row["model_tier"] if "model_tier" in keys and row["model_tier"] else "medium",
            routing_reason=row["routing_reason"] if "routing_reason" in keys and row["routing_reason"] else "",
            dpi=row["dpi"],
            total_pages=row["total_pages"],
            rendered_pages=row["rendered_pages"],
            completed_pages=row["completed_pages"],
            failed_pages=row["failed_pages"],
            status=JobStatus(row["status"]),
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
        )

    def _row_to_page(self, row: aiosqlite.Row) -> PageRecord:
        return PageRecord(
            job_id=row["job_id"],
            page_number=row["page_number"],
            status=PageStatus(row["status"]),
            image_path=row["image_path"],
            markdown_path=row["markdown_path"],
            markdown_content=row["markdown_content"],
            provider_name=row["provider_name"],
            model_name=row["model_name"],
            attempts=row["attempts"],
            duration_ms=row["duration_ms"],
            error_message=row["error_message"],
            updated_at=row["updated_at"],
        )

    # ── External Client API Keys (for future alternative frontends/views) ──────

    @staticmethod
    def _hash_api_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

    async def create_client_api_key(self, label: str) -> ClientApiKeyCreated:
        key_id = uuid.uuid4().hex[:12]
        raw_key = f"tmd_{secrets.token_urlsafe(24)}"
        key_prefix = f"{raw_key[:10]}...{raw_key[-4:]}"
        key_hash = self._hash_api_key(raw_key)
        now = utc_now_iso()

        await self.conn.execute(
            """
            INSERT INTO client_api_keys (id, label, key_prefix, key_hash, active, created_at, last_used_at)
            VALUES (?, ?, ?, ?, 1, ?, NULL)
            """,
            (key_id, label.strip(), key_prefix, key_hash, now),
        )
        await self.conn.commit()
        return ClientApiKeyCreated(
            id=key_id,
            label=label.strip(),
            key_prefix=key_prefix,
            active=True,
            created_at=now,
            last_used_at=None,
            api_key=raw_key,
        )

    async def list_client_api_keys(self) -> list[ClientApiKeyPublic]:
        cursor = await self.conn.execute(
            "SELECT * FROM client_api_keys ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [
            ClientApiKeyPublic(
                id=row["id"],
                label=row["label"],
                key_prefix=row["key_prefix"],
                active=bool(row["active"]),
                created_at=row["created_at"],
                last_used_at=row["last_used_at"],
            )
            for row in rows
        ]

    async def revoke_client_api_key(self, key_id: str) -> bool:
        cursor = await self.conn.execute(
            "UPDATE client_api_keys SET active = 0 WHERE id = ?",
            (key_id,),
        )
        await self.conn.commit()
        return cursor.rowcount > 0

    async def verify_client_api_key(self, raw_key: str) -> bool:
        if not raw_key:
            return False

        # Check static keys from .env (SYSTEM_API_KEYS)
        static_keys = {
            k.strip() for k in self.settings.system_api_keys.split(",") if k.strip()
        }
        if raw_key in static_keys:
            return True

        key_hash = self._hash_api_key(raw_key)
        cursor = await self.conn.execute(
            "SELECT id FROM client_api_keys WHERE key_hash = ? AND active = 1",
            (key_hash,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False

        await self.conn.execute(
            "UPDATE client_api_keys SET last_used_at = ? WHERE id = ?",
            (utc_now_iso(), row["id"]),
        )
        await self.conn.commit()
        return True

    # ── Persisted Processing Settings (Local PC vs API Keys) ──────────────────

    async def get_processing_config(self) -> ProcessingConfig:
        cursor = await self.conn.execute(
            "SELECT value FROM app_settings WHERE key = 'processing_config'"
        )
        row = await cursor.fetchone()
        data: dict[str, object] = {}
        if row is not None:
            try:
                data = json.loads(row["value"])
            except Exception:
                data = {}
        cfg = ProcessingConfig(
            processing_mode=ProcessingMode(str(data.get("processing_mode", "local"))),
            local_ocr_enabled=bool(data.get("local_ocr_enabled", True)),
            local_include_ascii=bool(data.get("local_include_ascii", True)),
            folder_queue_concurrency=int(data.get("folder_queue_concurrency", 1)),
            default_dpi=int(data.get("default_dpi", self.settings.pdf_render_dpi)),
            capabilities=detect_local_capabilities(),
        )
        return cfg

    async def update_processing_config(
        self, payload: ProcessingConfigUpdate
    ) -> ProcessingConfig:
        current = await self.get_processing_config()
        updates = payload.model_dump(exclude_unset=True)
        merged = current.model_dump(exclude={"capabilities"})
        merged.update(updates)
        updated = ProcessingConfig(**merged, capabilities=detect_local_capabilities())
        serialized = json.dumps(updated.model_dump(mode="json", exclude={"capabilities"}))
        now = utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at)
            VALUES ('processing_config', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (serialized, now),
        )
        await self.conn.commit()
        return updated

    # ── Folder Batches & Ordered Message Queue Persistence ────────────────────

    def batch_dir(self, batch_id: str) -> Path:
        return self.batches_dir / batch_id

    async def create_folder_batch(
        self,
        *,
        batch_id: str,
        folder_name: str,
        source_folder_path: str,
        output_folder_path: str,
        is_local_disk_output: bool,
        processing_mode: ProcessingMode,
        execution_mode: ExecutionMode,
        dpi: int,
        local_ocr_enabled: bool,
        local_include_ascii: bool,
        queue_concurrency: int,
        items: list[FolderBatchItemRecord],
    ) -> FolderBatchRecord:
        now = utc_now_iso()
        skipped_count = sum(1 for it in items if it.status == BatchItemStatus.SKIPPED)
        batch = FolderBatchRecord(
            id=batch_id,
            folder_name=folder_name,
            source_folder_path=source_folder_path,
            output_folder_path=output_folder_path,
            is_local_disk_output=is_local_disk_output,
            processing_mode=processing_mode,
            execution_mode=execution_mode,
            dpi=dpi,
            local_ocr_enabled=local_ocr_enabled,
            local_include_ascii=local_include_ascii,
            queue_concurrency=queue_concurrency,
            total_files=len(items),
            completed_files=0,
            copied_md_files=0,
            failed_files=0,
            skipped_files=skipped_count,
            status=BatchStatus.QUEUED,
            created_at=now,
            updated_at=now,
        )

        await self.conn.execute(
            """
            INSERT INTO folder_batches (
                id, folder_name, source_folder_path, output_folder_path, is_local_disk_output,
                processing_mode, execution_mode, dpi, local_ocr_enabled, local_include_ascii,
                queue_concurrency, total_files, completed_files, copied_md_files, failed_files,
                skipped_files, status, error_message, created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, NULL, ?, ?, NULL)
            """,
            (
                batch.id,
                batch.folder_name,
                batch.source_folder_path,
                batch.output_folder_path,
                1 if batch.is_local_disk_output else 0,
                batch.processing_mode.value,
                batch.execution_mode.value,
                batch.dpi,
                1 if batch.local_ocr_enabled else 0,
                1 if batch.local_include_ascii else 0,
                batch.queue_concurrency,
                batch.total_files,
                batch.skipped_files,
                batch.status.value,
                batch.created_at,
                batch.updated_at,
            ),
        )

        if items:
            await self.conn.executemany(
                """
                INSERT INTO folder_batch_items (
                    id, batch_id, order_index, relative_path, source_path,
                    output_relative_path, output_path, original_filename, output_filename,
                    file_category, status, job_id, processor_label, markdown_preview,
                    char_count, duration_ms, error_message, skip_reason, model_tier, routing_reason,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        it.id,
                        it.batch_id,
                        it.order_index,
                        it.relative_path,
                        it.source_path,
                        it.output_relative_path,
                        it.output_path,
                        it.original_filename,
                        it.output_filename,
                        it.file_category,
                        it.status.value,
                        it.job_id,
                        it.processor_label,
                        it.markdown_preview,
                        it.char_count,
                        it.duration_ms,
                        it.error_message,
                        it.skip_reason,
                        it.model_tier,
                        it.routing_reason,
                        it.created_at,
                        it.updated_at,
                        it.completed_at,
                    )
                    for it in items
                ],
            )
        await self.conn.commit()
        return batch

    async def list_folder_batches(self, limit: int = 30) -> list[FolderBatchRecord]:
        cursor = await self.conn.execute(
            "SELECT * FROM folder_batches ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_batch(row) for row in rows]

    async def get_folder_batch(self, batch_id: str) -> FolderBatchRecord | None:
        cursor = await self.conn.execute(
            "SELECT * FROM folder_batches WHERE id = ?", (batch_id,)
        )
        row = await cursor.fetchone()
        return self._row_to_batch(row) if row else None

    async def list_batch_items(self, batch_id: str) -> list[FolderBatchItemRecord]:
        cursor = await self.conn.execute(
            "SELECT * FROM folder_batch_items WHERE batch_id = ? ORDER BY order_index ASC",
            (batch_id,),
        )
        rows = await cursor.fetchall()
        return [self._row_to_batch_item(row) for row in rows]

    async def get_batch_item(self, item_id: str) -> FolderBatchItemRecord | None:
        cursor = await self.conn.execute(
            "SELECT * FROM folder_batch_items WHERE id = ?", (item_id,)
        )
        row = await cursor.fetchone()
        return self._row_to_batch_item(row) if row else None

    async def update_batch_status(
        self,
        batch_id: str,
        status: BatchStatus,
        error_message: str | None = None,
        finished: bool = False,
    ) -> FolderBatchRecord | None:
        now = utc_now_iso()
        if finished:
            await self.conn.execute(
                """
                UPDATE folder_batches
                SET status = ?, error_message = ?, updated_at = ?, finished_at = ?
                WHERE id = ?
                """,
                (status.value, error_message, now, now, batch_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE folder_batches
                SET status = ?, error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (status.value, error_message, now, batch_id),
            )
        await self.conn.commit()
        return await self.get_folder_batch(batch_id)

    async def update_batch_item(
        self,
        item_id: str,
        *,
        status: BatchItemStatus | None = None,
        job_id: str | None = None,
        processor_label: str | None = None,
        markdown_preview: str | None = None,
        char_count: int | None = None,
        duration_ms: int | None = None,
        error_message: str | None = None,
        skip_reason: str | None = None,
        model_tier: str | None = None,
        routing_reason: str | None = None,
        clear_error: bool = False,
        completed: bool = False,
    ) -> FolderBatchItemRecord | None:
        now = utc_now_iso()
        fields: list[str] = ["updated_at = ?"]
        values: list[object] = [now]

        if status is not None:
            fields.append("status = ?")
            values.append(status.value)
        if job_id is not None:
            fields.append("job_id = ?")
            values.append(job_id)
        if processor_label is not None:
            fields.append("processor_label = ?")
            values.append(processor_label)
        if markdown_preview is not None:
            fields.append("markdown_preview = ?")
            values.append(markdown_preview)
        if char_count is not None:
            fields.append("char_count = ?")
            values.append(char_count)
        if duration_ms is not None:
            fields.append("duration_ms = ?")
            values.append(duration_ms)
        if skip_reason is not None:
            fields.append("skip_reason = ?")
            values.append(skip_reason)
        if model_tier is not None:
            fields.append("model_tier = ?")
            values.append(model_tier)
        if routing_reason is not None:
            fields.append("routing_reason = ?")
            values.append(routing_reason)
        if clear_error:
            fields.append("error_message = NULL")
        elif error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)
        if completed:
            fields.append("completed_at = ?")
            values.append(now)

        values.append(item_id)
        await self.conn.execute(
            f"UPDATE folder_batch_items SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        await self.conn.commit()
        return await self.get_batch_item(item_id)

    async def refresh_batch_counters(self, batch_id: str) -> FolderBatchRecord | None:
        now = utc_now_iso()
        await self.conn.execute(
            """
            UPDATE folder_batches
            SET
                completed_files = (
                    SELECT COUNT(*) FROM folder_batch_items
                    WHERE batch_id = ? AND status IN ('done', 'copied_md')
                ),
                copied_md_files = (
                    SELECT COUNT(*) FROM folder_batch_items
                    WHERE batch_id = ? AND status = 'copied_md'
                ),
                failed_files = (
                    SELECT COUNT(*) FROM folder_batch_items
                    WHERE batch_id = ? AND status = 'error'
                ),
                skipped_files = (
                    SELECT COUNT(*) FROM folder_batch_items
                    WHERE batch_id = ? AND status = 'skipped'
                ),
                updated_at = ?
            WHERE id = ?
            """,
            (batch_id, batch_id, batch_id, batch_id, now, batch_id),
        )
        await self.conn.commit()
        return await self.get_folder_batch(batch_id)

    def _row_to_batch(self, row: aiosqlite.Row) -> FolderBatchRecord:
        return FolderBatchRecord(
            id=row["id"],
            folder_name=row["folder_name"],
            source_folder_path=row["source_folder_path"],
            output_folder_path=row["output_folder_path"],
            is_local_disk_output=bool(row["is_local_disk_output"]),
            processing_mode=ProcessingMode(row["processing_mode"]),
            execution_mode=ExecutionMode(row["execution_mode"]),
            dpi=row["dpi"],
            local_ocr_enabled=bool(row["local_ocr_enabled"]),
            local_include_ascii=bool(row["local_include_ascii"]),
            queue_concurrency=row["queue_concurrency"],
            total_files=row["total_files"],
            completed_files=row["completed_files"],
            copied_md_files=row["copied_md_files"],
            failed_files=row["failed_files"],
            skipped_files=row["skipped_files"],
            status=BatchStatus(row["status"]),
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
        )

    def _row_to_batch_item(self, row: aiosqlite.Row) -> FolderBatchItemRecord:
        keys = row.keys()
        skip_reason = row["skip_reason"] if "skip_reason" in keys else None
        model_tier = row["model_tier"] if "model_tier" in keys and row["model_tier"] else "medium"
        routing_reason = row["routing_reason"] if "routing_reason" in keys and row["routing_reason"] else ""
        return FolderBatchItemRecord(
            id=row["id"],
            batch_id=row["batch_id"],
            order_index=row["order_index"],
            relative_path=row["relative_path"],
            source_path=row["source_path"],
            output_relative_path=row["output_relative_path"],
            output_path=row["output_path"],
            original_filename=row["original_filename"],
            output_filename=row["output_filename"],
            file_category=row["file_category"],
            status=BatchItemStatus(row["status"]),
            job_id=row["job_id"],
            processor_label=row["processor_label"],
            markdown_preview=row["markdown_preview"],
            char_count=row["char_count"],
            duration_ms=row["duration_ms"],
            error_message=row["error_message"],
            skip_reason=skip_reason,
            model_tier=model_tier,
            routing_reason=routing_reason,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    # ── Cleanup / Clear Old Conversions (never deletes user disk _md outputs) ─

    def _safe_remove_internal_dir(self, target_dir: Path, allowed_parent: Path) -> None:
        try:
            resolved_parent = allowed_parent.resolve()
            resolved_target = target_dir.resolve()
            if resolved_target.parent == resolved_parent and resolved_target.exists():
                shutil.rmtree(resolved_target, ignore_errors=True)
        except Exception:
            pass

    async def delete_job(self, job_id: str) -> bool:
        cursor = await self.conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        await self.conn.commit()
        if cursor.rowcount > 0:
            self._safe_remove_internal_dir(self.job_dir(job_id), self.jobs_dir)
            return True
        return False

    async def delete_folder_batch(self, batch_id: str) -> bool:
        batch = await self.get_folder_batch(batch_id)
        if batch is None:
            return False
        # Also remove linked internal job rows created for AI pipeline items in this batch
        cursor_links = await self.conn.execute(
            "SELECT job_id FROM folder_batch_items WHERE batch_id = ? AND job_id IS NOT NULL",
            (batch_id,),
        )
        linked_job_ids = [row["job_id"] for row in await cursor_links.fetchall() if row["job_id"]]
        await self.conn.execute("DELETE FROM folder_batches WHERE id = ?", (batch_id,))
        for jid in linked_job_ids:
            await self.conn.execute("DELETE FROM jobs WHERE id = ?", (jid,))
        await self.conn.commit()

        for jid in linked_job_ids:
            self._safe_remove_internal_dir(self.job_dir(jid), self.jobs_dir)
        # Only remove internal staging folder under data/batches (never user's real local disk output!)
        if not batch.is_local_disk_output:
            try:
                out_parent = Path(batch.output_folder_path).resolve().parent
                self._safe_remove_internal_dir(out_parent, self.batches_dir)
            except Exception:
                pass
        return True

    async def clear_conversions(
        self,
        *,
        scope: str = "all",
        active_batch_ids: set[str] | None = None,
        active_job_ids: set[str] | None = None,
    ) -> dict[str, int]:
        """Clear finished/old conversions from SQLite and internal cache.

        Preserves currently running batches/jobs and NEVER deletes user output folders on disk.
        """
        active_batches = set(active_batch_ids or ())
        active_jobs = set(active_job_ids or ())
        cleared_batches = 0
        cleared_jobs = 0
        kept_active_batches = 0
        kept_active_jobs = 0

        if scope in {"all", "batches"}:
            cursor = await self.conn.execute("SELECT id, status FROM folder_batches")
            for row in await cursor.fetchall():
                bid = row["id"]
                if bid in active_batches or row["status"] in {BatchStatus.QUEUED.value, BatchStatus.RUNNING.value}:
                    if bid in active_batches:
                        kept_active_batches += 1
                        continue
                if await self.delete_folder_batch(bid):
                    cleared_batches += 1

        if scope in {"all", "jobs"}:
            cursor = await self.conn.execute("SELECT id, status FROM jobs")
            for row in await cursor.fetchall():
                jid = row["id"]
                if jid in active_jobs:
                    kept_active_jobs += 1
                    continue
                if await self.delete_job(jid):
                    cleared_jobs += 1

        return {
            "cleared_batches": cleared_batches,
            "cleared_jobs": cleared_jobs,
            "kept_active_batches": kept_active_batches,
            "kept_active_jobs": kept_active_jobs,
        }

    # ── Recent Converted Markdown Feed (Quick-Look Review) ────────────────────

    async def list_recent_markdown(self, limit: int = 30) -> list[RecentMarkdownItem]:
        results: list[RecentMarkdownItem] = []

        # 1. Recently completed folder batch items
        cursor = await self.conn.execute(
            """
            SELECT i.*, b.folder_name
            FROM folder_batch_items i
            JOIN folder_batches b ON b.id = i.batch_id
            WHERE i.status IN ('done', 'copied_md')
            ORDER BY COALESCE(i.completed_at, i.updated_at) DESC
            LIMIT ?
            """,
            (limit,),
        )
        for row in await cursor.fetchall():
            results.append(
                RecentMarkdownItem(
                    id=row["id"],
                    source_kind="batch_item",
                    batch_id=row["batch_id"],
                    job_id=row["job_id"],
                    folder_name=row["folder_name"],
                    order_index=row["order_index"],
                    original_filename=row["original_filename"],
                    output_filename=row["output_filename"],
                    relative_path=row["relative_path"],
                    source_path=row["source_path"],
                    output_relative_path=row["output_relative_path"],
                    output_path=row["output_path"],
                    file_category=row["file_category"],
                    status=row["status"],
                    processor_label=row["processor_label"] or "",
                    snippet=row["markdown_preview"] or "",
                    char_count=row["char_count"] or 0,
                    duration_ms=row["duration_ms"],
                    completed_at=row["completed_at"] or row["updated_at"],
                )
            )

        # 2. Recently completed single-file jobs (not already linked as a batch item)
        cursor_jobs = await self.conn.execute(
            """
            SELECT j.*
            FROM jobs j
            WHERE j.status IN ('completed', 'completed_with_errors')
              AND j.completed_pages > 0
              AND NOT EXISTS (
                  SELECT 1 FROM folder_batch_items i WHERE i.job_id = j.id
              )
            ORDER BY COALESCE(j.finished_at, j.updated_at) DESC
            LIMIT ?
            """,
            (limit,),
        )
        for row in await cursor_jobs.fetchall():
            out_path = Path(row["output_markdown_path"])
            snippet = ""
            char_count = 0
            if out_path.exists():
                try:
                    raw = out_path.read_text(encoding="utf-8", errors="replace")
                    char_count = len(raw)
                    snippet = raw.strip()[:500]
                except Exception:
                    pass
            raw_pm = row["processing_mode"] if "processing_mode" in row.keys() else "ai_pool"
            proc_label = "Procesamiento Local (PC)" if raw_pm == "local" else f"IA Pool ({row['execution_mode']})"
            results.append(
                RecentMarkdownItem(
                    id=f"job-{row['id']}",
                    source_kind="job",
                    batch_id=None,
                    job_id=row["id"],
                    folder_name=None,
                    order_index=None,
                    original_filename=row["original_filename"],
                    output_filename=row["output_filename"],
                    relative_path=row["original_filename"],
                    source_path=row["source_path"],
                    output_relative_path=row["output_filename"],
                    output_path=row["output_markdown_path"],
                    file_category=row["source_type"],
                    status=row["status"],
                    processor_label=proc_label,
                    snippet=snippet,
                    char_count=char_count,
                    duration_ms=None,
                    completed_at=row["finished_at"] or row["updated_at"],
                )
            )

        results.sort(key=lambda r: r.completed_at, reverse=True)
        return results[:limit]
