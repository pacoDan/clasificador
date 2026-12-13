from __future__ import annotations

import hashlib
import os
import re
import secrets
import uuid
from pathlib import Path

import aiosqlite

from backend.config import Settings
from backend.models import (
    AIProviderConfig,
    AIProviderCreate,
    AIProviderUpdate,
    ClientApiKeyCreated,
    ClientApiKeyPublic,
    ExecutionMode,
    JobRecord,
    JobStatus,
    PageRecord,
    PageStatus,
    ProviderKind,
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
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self.settings.ensure_dirs()
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._create_schema()
        await self._seed_initial_providers()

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
                execution_mode TEXT NOT NULL DEFAULT 'pool',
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

            CREATE INDEX IF NOT EXISTS idx_pages_job_status ON pages(job_id, status);
            CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
            """
        )
        await self.conn.commit()

    async def _seed_initial_providers(self) -> None:
        existing = await self.list_providers()
        if existing:
            return

        seeded = False

        def split_keys(raw: str) -> list[str]:
            return [k.strip() for k in raw.split(",") if k.strip()]

        for idx, key in enumerate(split_keys(self.settings.gemini_api_keys), start=1):
            await self.create_provider(
                AIProviderCreate(
                    name=f"Gemini Key #{idx}",
                    kind=ProviderKind.GEMINI,
                    model=self.settings.gemini_model,
                    api_key=key,
                    max_concurrency=2,
                    rpm_limit=60,
                    enabled=True,
                    priority=10,
                )
            )
            seeded = True

        for idx, key in enumerate(split_keys(self.settings.openai_api_keys), start=1):
            await self.create_provider(
                AIProviderCreate(
                    name=f"OpenAI Key #{idx}",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model=self.settings.openai_model,
                    api_key=key,
                    base_url="https://api.openai.com/v1",
                    max_concurrency=2,
                    rpm_limit=60,
                    enabled=True,
                    priority=20,
                )
            )
            seeded = True

        for idx, key in enumerate(split_keys(self.settings.openrouter_api_keys), start=1):
            await self.create_provider(
                AIProviderCreate(
                    name=f"OpenRouter Key #{idx}",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model=self.settings.openrouter_model,
                    api_key=key,
                    base_url="https://openrouter.ai/api/v1",
                    max_concurrency=2,
                    rpm_limit=60,
                    enabled=True,
                    priority=30,
                )
            )
            seeded = True

        for idx, key in enumerate(split_keys(self.settings.anthropic_api_keys), start=1):
            await self.create_provider(
                AIProviderCreate(
                    name=f"Anthropic Key #{idx}",
                    kind=ProviderKind.ANTHROPIC,
                    model=self.settings.anthropic_model,
                    api_key=key,
                    max_concurrency=2,
                    rpm_limit=50,
                    enabled=True,
                    priority=25,
                )
            )
            seeded = True

        if not seeded:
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
        provider = AIProviderConfig(
            id=uuid.uuid4().hex[:12],
            name=payload.name.strip(),
            kind=payload.kind,
            model=payload.model.strip(),
            api_key=payload.api_key.strip(),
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
        # Keep existing API key if UI sends empty/None during an edit that didn't touch key
        if "api_key" in updates and (updates["api_key"] is None or updates["api_key"] == ""):
            if current.kind != ProviderKind.MOCK:
                updates.pop("api_key", None)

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
    ) -> JobRecord:
        stem = Path(original_filename).stem or "documento"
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
            execution_mode=execution_mode,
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
                source_type, execution_mode, dpi, total_pages, rendered_pages,
                completed_pages, failed_pages, status, error_message,
                created_at, updated_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL, ?, ?, NULL)
            """,
            (
                job.id,
                job.original_filename,
                job.output_filename,
                job.source_path,
                job.output_markdown_path,
                job.source_type,
                job.execution_mode.value,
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
        return JobRecord(
            id=row["id"],
            original_filename=row["original_filename"],
            output_filename=row["output_filename"],
            source_path=row["source_path"],
            output_markdown_path=row["output_markdown_path"],
            source_type=row["source_type"],
            execution_mode=ExecutionMode(row["execution_mode"]),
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
