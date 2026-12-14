from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PageStatus(str, Enum):
    PENDING = "pending"
    RENDERING = "rendering"
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    ERROR = "error"


class ExecutionMode(str, Enum):
    POOL = "pool"
    SPECIALIST_3AI = "specialist_3ai"


class ProcessingMode(str, Enum):
    LOCAL = "local"
    AI_POOL = "ai_pool"


class ProviderKind(str, Enum):
    GEMINI = "gemini"
    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC = "anthropic"
    LOCAL = "local"
    MOCK = "mock"


class BatchStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BatchItemStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    DONE = "done"
    COPIED_MD = "copied_md"
    SKIPPED = "skipped"
    ERROR = "error"


def mask_api_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


class AIProviderCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    kind: ProviderKind
    model: str = Field(..., min_length=1, max_length=150)
    api_key: str = ""
    base_url: str = ""
    max_concurrency: int = Field(default=2, ge=1, le=32)
    rpm_limit: int = Field(default=60, ge=0, le=10000)
    enabled: bool = True
    priority: int = Field(default=10, ge=1, le=100)


class AIProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    kind: ProviderKind | None = None
    model: str | None = Field(default=None, min_length=1, max_length=150)
    api_key: str | None = None
    base_url: str | None = None
    max_concurrency: int | None = Field(default=None, ge=1, le=32)
    rpm_limit: int | None = Field(default=None, ge=0, le=10000)
    enabled: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=100)


class AIProviderConfig(BaseModel):
    id: str
    name: str
    kind: ProviderKind
    model: str
    api_key: str = ""
    base_url: str = ""
    max_concurrency: int = 2
    rpm_limit: int = 60
    enabled: bool = True
    priority: int = 10
    created_at: str = Field(default_factory=utc_now_iso)

    def to_public(self, runtime_stats: dict[str, Any] | None = None) -> AIProviderPublic:
        stats = runtime_stats or {}
        return AIProviderPublic(
            id=self.id,
            name=self.name,
            kind=self.kind,
            model=self.model,
            api_key_masked=mask_api_key(self.api_key),
            has_api_key=bool(self.api_key),
            base_url=self.base_url,
            max_concurrency=self.max_concurrency,
            rpm_limit=self.rpm_limit,
            enabled=self.enabled,
            priority=self.priority,
            created_at=self.created_at,
            in_flight=int(stats.get("in_flight", 0)),
            total_requests=int(stats.get("total_requests", 0)),
            total_errors=int(stats.get("total_errors", 0)),
            cooldown_remaining_s=float(stats.get("cooldown_remaining_s", 0.0)),
        )


class AIProviderPublic(BaseModel):
    id: str
    name: str
    kind: ProviderKind
    model: str
    api_key_masked: str
    has_api_key: bool
    base_url: str
    max_concurrency: int
    rpm_limit: int
    enabled: bool
    priority: int
    created_at: str
    in_flight: int = 0
    total_requests: int = 0
    total_errors: int = 0
    cooldown_remaining_s: float = 0.0


class PageRecord(BaseModel):
    job_id: str
    page_number: int
    status: PageStatus = PageStatus.PENDING
    image_path: str | None = None
    markdown_path: str | None = None
    markdown_content: str = ""
    provider_name: str | None = None
    model_name: str | None = None
    attempts: int = 0
    duration_ms: int | None = None
    error_message: str | None = None
    updated_at: str = Field(default_factory=utc_now_iso)


class JobRecord(BaseModel):
    id: str
    original_filename: str
    output_filename: str
    source_path: str
    output_markdown_path: str
    source_type: str = "pdf"
    processing_mode: ProcessingMode = ProcessingMode.AI_POOL
    execution_mode: ExecutionMode = ExecutionMode.POOL
    model_tier: str = "medium"
    routing_reason: str = ""
    dpi: int = 160
    total_pages: int = 0
    rendered_pages: int = 0
    completed_pages: int = 0
    failed_pages: int = 0
    status: JobStatus = JobStatus.QUEUED
    error_message: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None


class JobDetail(BaseModel):
    job: JobRecord
    pages: list[PageRecord]
    assembled_markdown: str = ""


class ProcessingConfig(BaseModel):
    processing_mode: ProcessingMode = ProcessingMode.LOCAL
    local_ocr_enabled: bool = True
    local_include_ascii: bool = True
    folder_queue_concurrency: int = Field(default=1, ge=1, le=4)
    default_dpi: int = Field(default=160, ge=96, le=300)
    capabilities: dict[str, bool] = Field(default_factory=dict)


class ProcessingConfigUpdate(BaseModel):
    processing_mode: ProcessingMode | None = None
    local_ocr_enabled: bool | None = None
    local_include_ascii: bool | None = None
    folder_queue_concurrency: int | None = Field(default=None, ge=1, le=4)
    default_dpi: int | None = Field(default=None, ge=96, le=300)


class FolderScanRequest(BaseModel):
    source_folder_path: str = Field(..., min_length=1)
    output_folder_path: str | None = None


class FolderScanItem(BaseModel):
    order_index: int
    relative_path: str
    output_relative_path: str
    original_filename: str
    output_filename: str
    file_category: str
    action: str  # "convert", "copy_md", "skip"
    size_bytes: int = 0
    skip_reason: str | None = None
    model_tier: str = "medium"
    routing_reason: str = ""


class FolderScanResponse(BaseModel):
    folder_name: str
    source_folder_path: str
    output_folder_path: str
    total_files: int
    convertible_files: int
    markdown_files: int
    skipped_files: int
    counts_by_category: dict[str, int]
    items: list[FolderScanItem]


class FolderBatchCreateRequest(BaseModel):
    source_folder_path: str = Field(..., min_length=1)
    output_folder_path: str | None = None
    processing_mode: ProcessingMode = ProcessingMode.LOCAL
    execution_mode: ExecutionMode = ExecutionMode.POOL
    dpi: int = Field(default=160, ge=96, le=300)
    local_ocr_enabled: bool = True
    local_include_ascii: bool = True
    queue_concurrency: int = Field(default=1, ge=1, le=4)


class FolderBatchItemRecord(BaseModel):
    id: str
    batch_id: str
    order_index: int
    relative_path: str
    source_path: str
    output_relative_path: str
    output_path: str
    original_filename: str
    output_filename: str
    file_category: str
    status: BatchItemStatus = BatchItemStatus.QUEUED
    job_id: str | None = None
    processor_label: str | None = None
    markdown_preview: str = ""
    char_count: int = 0
    duration_ms: int | None = None
    error_message: str | None = None
    skip_reason: str | None = None
    model_tier: str = "medium"
    routing_reason: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None


class FolderBatchRecord(BaseModel):
    id: str
    folder_name: str
    source_folder_path: str
    output_folder_path: str
    is_local_disk_output: bool = True
    processing_mode: ProcessingMode = ProcessingMode.LOCAL
    execution_mode: ExecutionMode = ExecutionMode.POOL
    dpi: int = 160
    local_ocr_enabled: bool = True
    local_include_ascii: bool = True
    queue_concurrency: int = 1
    total_files: int = 0
    completed_files: int = 0
    copied_md_files: int = 0
    failed_files: int = 0
    skipped_files: int = 0
    status: BatchStatus = BatchStatus.QUEUED
    error_message: str | None = None
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None


class FolderBatchDetail(BaseModel):
    batch: FolderBatchRecord
    items: list[FolderBatchItemRecord]


class RecentMarkdownItem(BaseModel):
    id: str
    source_kind: str  # "batch_item" | "job"
    batch_id: str | None = None
    job_id: str | None = None
    folder_name: str | None = None
    order_index: int | None = None
    original_filename: str
    output_filename: str
    relative_path: str
    source_path: str = ""
    output_relative_path: str
    output_path: str
    file_category: str
    status: str
    processor_label: str = ""
    snippet: str = ""
    char_count: int = 0
    duration_ms: int | None = None
    completed_at: str


class LocalFileJobCreateRequest(BaseModel):
    source_file_path: str = Field(..., min_length=1)
    processing_mode: ProcessingMode = ProcessingMode.LOCAL
    execution_mode: ExecutionMode = ExecutionMode.POOL
    dpi: int = Field(default=160, ge=96, le=300)


class ClearConversionsRequest(BaseModel):
    scope: str = Field(default="all")  # "all" | "batches" | "jobs"


class ClearConversionsResponse(BaseModel):
    cleared_batches: int = 0
    cleared_jobs: int = 0
    kept_active_batches: int = 0
    kept_active_jobs: int = 0


class ClientApiKeyCreate(BaseModel):
    label: str = Field(..., min_length=1, max_length=100)


class ClientApiKeyPublic(BaseModel):
    id: str
    label: str
    key_prefix: str
    active: bool = True
    created_at: str
    last_used_at: str | None = None


class ClientApiKeyCreated(ClientApiKeyPublic):
    api_key: str

