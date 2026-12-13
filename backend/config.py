from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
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

    # Optional initial API key seeding from environment variables
    gemini_api_keys: str = ""
    gemini_model: str = "gemini-2.5-flash"
    openai_api_keys: str = ""
    openai_model: str = "gpt-4o-mini"
    openrouter_api_keys: str = ""
    openrouter_model: str = "google/gemini-2.5-flash"
    anthropic_api_keys: str = ""
    anthropic_model: str = "claude-3-5-sonnet-latest"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "todos_a_md.db"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
