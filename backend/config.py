from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.models import ProviderKind

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"

_PLACEHOLDER_KEYS = frozenset(
    {
        "key1",
        "key2",
        "key3",
        "sk-xxx",
        "sk-or-xxx",
        "sk-ant-xxx",
        "gsk_xxx",
        "your_api_key",
        "your-api-key",
        "tu_api_key",
        "api_key_here",
        "changeme",
    }
)


def parse_api_key_list(*raw_values: str) -> list[str]:
    """Parse one or more comma/semicolon/newline-separated API key strings safely.

    Strips whitespace, surrounding quotes, accidental 'Bearer ' prefixes, ignores
    obvious template placeholders, and deduplicates while preserving order.
    """
    keys: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if not raw:
            continue
        for token in re.split(r"[,;\r\n]+", raw):
            cleaned = token.strip().strip('"').strip("'").strip()
            if cleaned.lower().startswith("bearer "):
                cleaned = cleaned[7:].strip()
            if not cleaned:
                continue
            if cleaned.lower() in _PLACEHOLDER_KEYS:
                continue
            if cleaned not in seen:
                seen.add(cleaned)
                keys.append(cleaned)
    return keys


@dataclass(frozen=True, slots=True)
class EnvProviderSpec:
    """Normalized AI provider specification read from `.env` / environment variables."""

    name: str
    legacy_name: str
    kind: ProviderKind
    model: str
    api_key: str
    base_url: str
    max_concurrency: int
    rpm_limit: int
    priority: int


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(DEFAULT_ENV_FILE, ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_host: str = "127.0.0.1"
    app_port: int = 8000
    frontend_port: int = 5173
    data_dir: Path = Path("data")

    # External Views / Headless API settings
    cors_origins: str = "*"
    require_client_api_key: bool = False
    system_api_keys: str = ""

    # PDF rasterization settings (PyMuPDF)
    pdf_render_dpi: int = 160
    pdf_image_format: str = "png"
    pdf_render_workers: int = 4

    # Async AI pipeline settings
    default_max_retries: int = 3
    page_request_timeout_seconds: int = 120
    queue_maxsize: int = 256

    # Optional API keys from `.env` (supports both singular and comma-separated plural vars)
    gemini_api_key: str = ""
    gemini_api_keys: str = ""
    google_api_key: str = ""
    gemini_model: str = "gemini-flash-latest"
    gemini_base_url: str = ""

    openai_api_key: str = ""
    openai_api_keys: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = "https://api.openai.com/v1"

    openrouter_api_key: str = ""
    openrouter_api_keys: str = ""
    openrouter_model: str = "google/gemini-2.5-flash"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    groq_api_key: str = ""
    groq_api_keys: str = ""
    groq_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"
    groq_base_url: str = "https://api.groq.com/openai/v1"

    anthropic_api_key: str = ""
    anthropic_api_keys: str = ""
    anthropic_model: str = "claude-3-5-sonnet-latest"
    anthropic_base_url: str = "https://api.anthropic.com"

    @property
    def env_file_path(self) -> Path:
        return DEFAULT_ENV_FILE

    @property
    def db_path(self) -> Path:
        return self.data_dir / "todos_a_md.db"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def batches_dir(self) -> Path:
        return self.data_dir / "batches"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.batches_dir.mkdir(parents=True, exist_ok=True)

    def configured_env_providers(self) -> list[EnvProviderSpec]:
        """Collect all AI provider API keys configured via `.env` / environment variables."""
        specs: list[EnvProviderSpec] = []

        gemini_keys = parse_api_key_list(
            self.gemini_api_keys,
            self.gemini_api_key,
            self.google_api_key,
        )
        for idx, key in enumerate(gemini_keys, start=1):
            specs.append(
                EnvProviderSpec(
                    name=f"Gemini Key #{idx} (.env)",
                    legacy_name=f"Gemini Key #{idx}",
                    kind=ProviderKind.GEMINI,
                    model=self.gemini_model.strip() or "gemini-flash-latest",
                    api_key=key,
                    base_url=self.gemini_base_url.strip(),
                    max_concurrency=2,
                    rpm_limit=60,
                    priority=10,
                )
            )

        openai_keys = parse_api_key_list(self.openai_api_keys, self.openai_api_key)
        for idx, key in enumerate(openai_keys, start=1):
            specs.append(
                EnvProviderSpec(
                    name=f"OpenAI Key #{idx} (.env)",
                    legacy_name=f"OpenAI Key #{idx}",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model=self.openai_model.strip() or "gpt-4o-mini",
                    api_key=key,
                    base_url=self.openai_base_url.strip() or "https://api.openai.com/v1",
                    max_concurrency=2,
                    rpm_limit=60,
                    priority=20,
                )
            )

        openrouter_keys = parse_api_key_list(self.openrouter_api_keys, self.openrouter_api_key)
        for idx, key in enumerate(openrouter_keys, start=1):
            specs.append(
                EnvProviderSpec(
                    name=f"OpenRouter Key #{idx} (.env)",
                    legacy_name=f"OpenRouter Key #{idx}",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model=self.openrouter_model.strip() or "google/gemini-2.5-flash",
                    api_key=key,
                    base_url=self.openrouter_base_url.strip() or "https://openrouter.ai/api/v1",
                    max_concurrency=2,
                    rpm_limit=60,
                    priority=30,
                )
            )

        groq_keys = parse_api_key_list(self.groq_api_keys, self.groq_api_key)
        for idx, key in enumerate(groq_keys, start=1):
            specs.append(
                EnvProviderSpec(
                    name=f"Groq Key #{idx} (.env)",
                    legacy_name=f"Groq Key #{idx}",
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    model=self.groq_model.strip() or "meta-llama/llama-4-scout-17b-16e-instruct",
                    api_key=key,
                    base_url=self.groq_base_url.strip() or "https://api.groq.com/openai/v1",
                    max_concurrency=2,
                    rpm_limit=30,
                    priority=28,
                )
            )

        anthropic_keys = parse_api_key_list(self.anthropic_api_keys, self.anthropic_api_key)
        for idx, key in enumerate(anthropic_keys, start=1):
            specs.append(
                EnvProviderSpec(
                    name=f"Anthropic Key #{idx} (.env)",
                    legacy_name=f"Anthropic Key #{idx}",
                    kind=ProviderKind.ANTHROPIC,
                    model=self.anthropic_model.strip() or "claude-3-5-sonnet-latest",
                    api_key=key,
                    base_url=self.anthropic_base_url.strip() or "https://api.anthropic.com",
                    max_concurrency=2,
                    rpm_limit=50,
                    priority=25,
                )
            )

        return specs

    @classmethod
    def reload_from_env(cls, env_file: Path | str | None = None) -> Settings:
        """Instantiate a fresh Settings object re-reading `.env` from disk."""
        target = env_file if env_file is not None else (DEFAULT_ENV_FILE, ".env")
        return cls(_env_file=target)

