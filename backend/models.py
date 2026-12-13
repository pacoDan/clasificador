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


class ProviderKind(str, Enum):
    GEMINI = "gemini"
    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC = "anthropic"
    MOCK = "mock"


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
    execution_mode: ExecutionMode = ExecutionMode.POOL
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

