from __future__ import annotations

import asyncio
import io
import os
import platform
import subprocess
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.adapters.source_adapters import get_ingestor_for_file, supported_extensions
from backend.ai.pool import AIProviderPool
from backend.ai.providers import AIProviderClient, ProviderError
from backend.commands import (
    CancelJobCommand,
    CommandBus,
    CreateClientApiKeyCommand,
    CreateProviderCommand,
    DeleteProviderCommand,
    RetryPageCommand,
    RevokeClientApiKeyCommand,
    StartDocumentJobCommand,
    SyncEnvProvidersCommand,
    UpdateProviderCommand,
)
from backend.config import Settings
from backend.local_engine import VISUAL_PIPELINE_EXTENSIONS, detect_local_capabilities
from backend.models import (
    AIProviderCreate,
    AIProviderPublic,
    AIProviderUpdate,
    ClearConversionsRequest,
    ClearConversionsResponse,
    ClientApiKeyCreate,
    ClientApiKeyCreated,
    ClientApiKeyPublic,
    ExecutionMode,
    FolderBatchCreateRequest,
    FolderBatchDetail,
    FolderBatchItemRecord,
    FolderBatchRecord,
    FolderScanRequest,
    FolderScanResponse,
    JobDetail,
    JobRecord,
    LocalFileJobCreateRequest,
    ProcessingConfig,
    ProcessingConfigUpdate,
    ProcessingMode,
    RecentMarkdownItem,
)
from backend.pipeline.assembler import OrderedMarkdownAssembler
from backend.pipeline.engine import PipelineEngine
from backend.pipeline.events import EventBus
from backend.pipeline.folder_queue import (
    FolderBatchQueue,
    compute_default_output_folder,
    plan_folder_scan,
)
from backend.pipeline.routing import analyze_file_routing
from backend.storage import Storage, sanitize_filename

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@dataclass
class AppRuntime:
    settings: Settings
    storage: Storage
    pool: AIProviderPool
    client: AIProviderClient
    events: EventBus
    engine: PipelineEngine
    folder_queue: FolderBatchQueue
    bus: CommandBus


def _pick_folder_dialog() -> str:
    """Open native OS folder picker on the local PC and return chosen path (or empty string)."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(title="Seleccionar carpeta para convertir a Markdown (.md)")
        root.destroy()
        return selected or ""
    except Exception:
        return ""


def _pick_file_dialog() -> str:
    """Open native OS file picker on the local PC and return chosen file path (or empty string)."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askopenfilename(
            title="Seleccionar archivo para convertir a Markdown (.md)",
            filetypes=[
                ("Todos los documentos y multimedia", "*.*"),
                ("PDF y eBooks", "*.pdf *.epub *.xps *.oxps"),
                ("Office (Word, PowerPoint, Excel)", "*.doc *.docx *.ppt *.pptx *.xls *.xlsx *.xlsm *.xlsb *.odt *.odp *.ods *.rtf"),
                ("Imágenes", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff *.gif *.svg"),
                ("Audio y Video", "*.mp4 *.mkv *.avi *.mov *.webm *.mp3 *.wav *.m4a *.flac *.ogg"),
            ],
        )
        root.destroy()
        return selected or ""
    except Exception:
        return ""


def _compute_local_file_output_md(source_file: Path) -> Path:
    resolved = source_file.resolve()
    if resolved.suffix.lower() in {".md", ".markdown"}:
        return resolved.with_name(f"{resolved.stem}_copia.md")
    return resolved.with_name(f"{resolved.stem}.md")


def _open_path_in_os(target: Path, *, select_file: bool = False) -> Path:
    """Open a directory (or select a file inside its parent folder) in the OS file explorer."""
    resolved = target.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"La ruta no existe en disco: {resolved}")
    folder = resolved if resolved.is_dir() else resolved.parent
    sys_name = platform.system().lower()
    if sys_name == "windows":
        if select_file and resolved.is_file():
            subprocess.Popen(["explorer", "/select,", str(resolved)])
        else:
            os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys_name == "darwin":
        if select_file and resolved.is_file():
            subprocess.Popen(["open", "-R", str(resolved)])
        else:
            subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])
    return folder


def _safe_relative_subpath(raw_rel: str, fallback_name: str) -> Path:
    normalized = raw_rel.replace("\\", "/").strip("/")
    parts = [p for p in normalized.split("/") if p and p not in {".", ".."}]
    if not parts:
        return Path(sanitize_filename(fallback_name))
    cleaned_parts = [sanitize_filename(p) for p in parts]
    return Path(*cleaned_parts)


def _runtime(request: Request) -> AppRuntime:
    return request.app.state.runtime


def _extract_client_api_key(request: Request) -> str:
    header_key = request.headers.get("x-api-key", "").strip()
    if header_key:
        return header_key
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.query_params.get("api_key", "").strip()


async def _enforce_client_api_key(request: Request) -> None:
    """Protect API endpoints when REQUIRE_CLIENT_API_KEY=true for external views."""
    rt = _runtime(request)
    if not rt.settings.require_client_api_key:
        return
    provided = _extract_client_api_key(request)
    if not await rt.storage.verify_client_api_key(provided):
        raise HTTPException(
            status_code=401,
            detail="API key de cliente inválida o ausente. Envía header 'X-API-Key' o 'Authorization: Bearer <key>'.",
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        storage = Storage(cfg)
        await storage.init()

        pool = AIProviderPool()
        await pool.sync_providers(await storage.list_providers())

        client = AIProviderClient(timeout_seconds=cfg.page_request_timeout_seconds)
        events = EventBus()
        engine = PipelineEngine(
            settings=cfg,
            storage=storage,
            pool=pool,
            client=client,
            events=events,
        )
        folder_queue = FolderBatchQueue(
            settings=cfg,
            storage=storage,
            engine=engine,
            events=events,
        )
        bus = CommandBus()

        app.state.runtime = AppRuntime(
            settings=cfg,
            storage=storage,
            pool=pool,
            client=client,
            events=events,
            engine=engine,
            folder_queue=folder_queue,
            bus=bus,
        )
        try:
            yield
        finally:
            await folder_queue.shutdown()
            await engine.shutdown()
            await client.close()
            await storage.close()

    app = FastAPI(
        title="Todos a MD API",
        description=(
            "API headless asíncrona para convertir PDFs e imágenes a Markdown con PlantUML y arte ASCII. "
            "Diseñada con patrones Adapter y Command para integrarse fácilmente con múltiples vistas."
        ),
        version="0.2.0",
        lifespan=lifespan,
    )

    # Enable CORS so decoupled frontend (port 5173) and any future external view can consume this API
    origins = [o.strip() for o in cfg.cors_origins.split(",") if o.strip()] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    auth_dep = [Depends(_enforce_client_api_key)]

    # ── Health & Headless Discovery ────────────────────────────────────────────

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        rt = _runtime(request)
        proc_cfg = await rt.storage.get_processing_config()
        return {
            "status": "ok",
            "enabled_providers": rt.pool.enabled_count(),
            "total_concurrency_capacity": rt.pool.total_capacity(),
            "supported_extensions": list(supported_extensions()),
            "require_client_api_key": rt.settings.require_client_api_key,
            "processing_mode": proc_cfg.processing_mode.value,
            "local_capabilities": detect_local_capabilities(),
            "env_file_exists": rt.settings.env_file_path.exists(),
        }

    @app.get("/api/capabilities", dependencies=auth_dep)
    async def capabilities(request: Request) -> dict[str, object]:
        """Self-describing endpoint so future alternative frontends can discover capabilities."""
        rt = _runtime(request)
        return {
            "api_version": "0.3.0",
            "patterns": ["Adapter (AIProviderAdapter, DocumentSourceAdapter, MarkdownDiagramNormalizer)", "Command (CommandBus)", "MessageQueue (FolderBatchQueue)"],
            "processing_modes": [m.value for m in ProcessingMode],
            "execution_modes": [m.value for m in ExecutionMode],
            "registered_ai_adapters": [k.value for k in rt.client.registry.registered_kinds()],
            "supported_extensions": list(supported_extensions()),
            "local_capabilities": detect_local_capabilities(),
            "require_client_api_key": rt.settings.require_client_api_key,
            "diagram_rules": {
                "uml_diagrams": "plantuml (@startuml...@enduml)",
                "non_uml_graphics": "ascii art inside ```ascii``` code blocks",
            },
            "endpoints": {
                "processing_settings": "/api/settings/processing",
                "providers": "/api/providers",
                "client_keys": "/api/client-keys",
                "jobs": "/api/jobs",
                "jobs_local_path": "/api/jobs/local-path",
                "job_sse": "/api/jobs/{job_id}/events",
                "job_markdown": "/api/jobs/{job_id}/markdown",
                "job_open_folder": "/api/jobs/{job_id}/open-folder",
                "folders_scan": "/api/folders/scan",
                "folders_process": "/api/folders/process",
                "folders_upload": "/api/folders/upload",
                "folders": "/api/folders",
                "folders_open_source": "/api/folders/{batch_id}/open-source",
                "folders_open_output": "/api/folders/{batch_id}/open-output",
                "conversions_clear": "/api/conversions/clear",
                "recent_markdown": "/api/recent-markdown",
                "recent_sse": "/api/events/recent",
                "pick_folder": "/api/system/pick-folder",
                "pick_file": "/api/system/pick-file",
                "openapi_docs": "/docs",
            },
        }

    # ── Processing Configuration (Local PC vs API Keys) ───────────────────────

    @app.get("/api/settings/processing", response_model=ProcessingConfig, dependencies=auth_dep)
    async def get_processing_settings(request: Request) -> ProcessingConfig:
        rt = _runtime(request)
        return await rt.storage.get_processing_config()

    @app.put("/api/settings/processing", response_model=ProcessingConfig, dependencies=auth_dep)
    async def update_processing_settings(
        payload: ProcessingConfigUpdate, request: Request
    ) -> ProcessingConfig:
        rt = _runtime(request)
        return await rt.storage.update_processing_config(payload)

    # ── Local PC Helper: Native OS Folder Picker ──────────────────────────────

    @app.post("/api/system/pick-folder", dependencies=auth_dep)
    async def pick_local_folder() -> dict[str, object]:
        selected = await asyncio.to_thread(_pick_folder_dialog)
        if not selected:
            return {"cancelled": True, "source_folder_path": "", "output_folder_path": ""}
        src = Path(selected).resolve()
        out = compute_default_output_folder(src)
        return {
            "cancelled": False,
            "folder_name": src.name,
            "source_folder_path": str(src),
            "output_folder_path": str(out),
        }

    @app.post("/api/system/pick-file", dependencies=auth_dep)
    async def pick_local_file() -> dict[str, object]:
        selected = await asyncio.to_thread(_pick_file_dialog)
        if not selected:
            return {
                "cancelled": True,
                "filename": "",
                "source_file_path": "",
                "source_folder_path": "",
                "output_file_path": "",
            }
        src = Path(selected).resolve()
        out = _compute_local_file_output_md(src)
        return {
            "cancelled": False,
            "filename": src.name,
            "source_file_path": str(src),
            "source_folder_path": str(src.parent),
            "output_file_path": str(out),
        }

    # ── External Client API Keys (for future alternative views / apps) ─────────

    @app.get("/api/client-keys", response_model=list[ClientApiKeyPublic], dependencies=auth_dep)
    async def list_client_keys(request: Request) -> list[ClientApiKeyPublic]:
        rt = _runtime(request)
        return await rt.storage.list_client_api_keys()

    @app.post(
        "/api/client-keys",
        response_model=ClientApiKeyCreated,
        status_code=201,
        dependencies=auth_dep,
    )
    async def create_client_key(
        payload: ClientApiKeyCreate, request: Request
    ) -> ClientApiKeyCreated:
        rt = _runtime(request)
        return await rt.bus.dispatch(
            CreateClientApiKeyCommand(storage=rt.storage, label=payload.label)
        )

    @app.delete("/api/client-keys/{key_id}", dependencies=auth_dep)
    async def revoke_client_key(key_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        revoked = await rt.bus.dispatch(
            RevokeClientApiKeyCommand(storage=rt.storage, key_id=key_id)
        )
        if not revoked:
            raise HTTPException(status_code=404, detail="Client API key no encontrada")
        return {"revoked": True}

    @app.get("/api/client-keys/verify")
    async def verify_client_key(request: Request) -> dict[str, object]:
        rt = _runtime(request)
        provided = _extract_client_api_key(request)
        valid = await rt.storage.verify_client_api_key(provided)
        return {
            "valid": valid,
            "auth_required": rt.settings.require_client_api_key,
        }

    # ── AI Providers / API Keys (Hot-Swappable via CommandBus) ─────────────────

    @app.get("/api/providers", response_model=list[AIProviderPublic], dependencies=auth_dep)
    async def list_providers(request: Request) -> list[AIProviderPublic]:
        rt = _runtime(request)
        providers = await rt.storage.list_providers()
        return [p.to_public(rt.pool.runtime_stats(p.id)) for p in providers]

    @app.get("/api/providers/env-status", dependencies=auth_dep)
    async def get_env_provider_status(request: Request) -> dict[str, object]:
        rt = _runtime(request)
        env_path = rt.settings.env_file_path
        fresh = Settings.reload_from_env(env_file=env_path) if env_path.exists() else rt.settings
        specs = fresh.configured_env_providers()
        by_kind: dict[str, int] = {}
        for spec in specs:
            by_kind[spec.kind.value] = by_kind.get(spec.kind.value, 0) + 1
        return {
            "env_file_path": str(env_path),
            "env_file_exists": env_path.exists(),
            "detected_keys_count": len(specs),
            "detected_by_kind": by_kind,
        }

    @app.post("/api/providers/sync-env", dependencies=auth_dep)
    async def sync_env_providers_endpoint(request: Request) -> dict[str, object]:
        rt = _runtime(request)
        stats = await rt.bus.dispatch(
            SyncEnvProvidersCommand(
                storage=rt.storage,
                pool=rt.pool,
                env_file=rt.settings.env_file_path,
                reenable_existing=True,
            )
        )
        providers = await rt.storage.list_providers()
        return {
            "env_file_path": str(rt.settings.env_file_path),
            "env_file_exists": rt.settings.env_file_path.exists(),
            "stats": stats,
            "providers": [p.to_public(rt.pool.runtime_stats(p.id)).model_dump() for p in providers],
        }

    @app.post("/api/providers/{provider_id}/test", dependencies=auth_dep)
    async def test_provider_endpoint(provider_id: str, request: Request) -> dict[str, object]:
        rt = _runtime(request)
        provider = await rt.storage.get_provider(provider_id)
        if provider is None:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado")
        try:
            reply = await rt.client.test_provider(provider)
            return {
                "ok": True,
                "provider_id": provider.id,
                "name": provider.name,
                "kind": provider.kind.value,
                "model": provider.model,
                "response_preview": reply[:200],
                "error": None,
            }
        except (ProviderError, ValueError) as exc:
            return {
                "ok": False,
                "provider_id": provider.id,
                "name": provider.name,
                "kind": provider.kind.value,
                "model": provider.model,
                "response_preview": "",
                "error": str(exc),
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider_id": provider.id,
                "name": provider.name,
                "kind": provider.kind.value,
                "model": provider.model,
                "response_preview": "",
                "error": f"[{provider.name}] Error inesperado: {exc}",
            }

    @app.post(
        "/api/providers",
        response_model=AIProviderPublic,
        status_code=201,
        dependencies=auth_dep,
    )
    async def create_provider(
        payload: AIProviderCreate, request: Request
    ) -> AIProviderPublic:
        rt = _runtime(request)
        try:
            created = await rt.bus.dispatch(
                CreateProviderCommand(storage=rt.storage, pool=rt.pool, payload=payload)
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return created.to_public(rt.pool.runtime_stats(created.id))

    @app.put(
        "/api/providers/{provider_id}",
        response_model=AIProviderPublic,
        dependencies=auth_dep,
    )
    async def update_provider(
        provider_id: str, payload: AIProviderUpdate, request: Request
    ) -> AIProviderPublic:
        rt = _runtime(request)
        try:
            updated = await rt.bus.dispatch(
                UpdateProviderCommand(
                    storage=rt.storage,
                    pool=rt.pool,
                    provider_id=provider_id,
                    payload=payload,
                )
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado")
        return updated.to_public(rt.pool.runtime_stats(updated.id))

    @app.delete("/api/providers/{provider_id}", dependencies=auth_dep)
    async def delete_provider(provider_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        deleted = await rt.bus.dispatch(
            DeleteProviderCommand(
                storage=rt.storage, pool=rt.pool, provider_id=provider_id
            )
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Proveedor no encontrado")
        return {"deleted": True}

    # ── Jobs & Document Processing (via CommandBus) ────────────────────────────

    @app.get("/api/jobs", response_model=list[JobRecord], dependencies=auth_dep)
    async def list_jobs(
        request: Request, limit: int = Query(default=30, ge=1, le=200)
    ) -> list[JobRecord]:
        rt = _runtime(request)
        return await rt.storage.list_jobs(limit=limit)

    @app.post("/api/jobs", response_model=JobRecord, status_code=201, dependencies=auth_dep)
    async def create_job(
        request: Request,
        file: UploadFile = File(...),
        execution_mode: ExecutionMode = Form(default=ExecutionMode.POOL),
        processing_mode: ProcessingMode = Form(default=ProcessingMode.AI_POOL),
        dpi: int = Form(default=160),
    ) -> JobRecord:
        rt = _runtime(request)

        safe_dpi = max(96, min(300, dpi))
        original_name = sanitize_filename(file.filename or "documento.pdf")
        job_id = uuid.uuid4().hex[:12]

        source_dir = rt.storage.job_source_dir(job_id)
        source_dir.mkdir(parents=True, exist_ok=True)
        source_path = source_dir / original_name

        try:
            get_ingestor_for_file(source_path)
        except ValueError as exc:
            decision_pre = await asyncio.to_thread(analyze_file_routing, source_path, check_image_blur=False)
            if decision_pre.should_skip and decision_pre.skip_reason:
                raise HTTPException(status_code=400, detail=decision_pre.skip_reason) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        needs_ai_pool = (
            processing_mode == ProcessingMode.AI_POOL
            and source_path.suffix.lower() in VISUAL_PIPELINE_EXTENSIONS
        )
        if needs_ai_pool and rt.pool.enabled_count() == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay proveedores de IA activos. Cambia a Procesamiento Local (PC) o habilita al menos una API key.",
            )

        with source_path.open("wb") as out_file:
            while chunk := await file.read(1024 * 1024):
                out_file.write(chunk)
        await file.close()

        decision = await asyncio.to_thread(analyze_file_routing, source_path, check_image_blur=True)
        if decision.should_skip:
            source_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=400,
                detail=decision.skip_reason or f"El archivo '{original_name}' no se procesa a Markdown.",
            )

        effective_dpi = (
            max(safe_dpi, decision.recommended_dpi)
            if decision.tier.value == "best_cnn"
            else min(safe_dpi, decision.recommended_dpi)
            if decision.tier.value == "small"
            else safe_dpi
        )

        try:
            return await rt.bus.dispatch(
                StartDocumentJobCommand(
                    storage=rt.storage,
                    engine=rt.engine,
                    job_id=job_id,
                    original_filename=original_name,
                    source_path=source_path,
                    execution_mode=execution_mode,
                    processing_mode=processing_mode,
                    dpi=effective_dpi,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                )
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"No se pudo procesar el documento '{original_name}': {exc}",
            ) from exc

    @app.post("/api/jobs/local-path", response_model=JobRecord, status_code=201, dependencies=auth_dep)
    async def create_job_from_local_path(
        payload: LocalFileJobCreateRequest, request: Request
    ) -> JobRecord:
        rt = _runtime(request)
        src = Path(payload.source_file_path.strip()).resolve()
        if not src.exists() or not src.is_file():
            raise HTTPException(status_code=400, detail=f"El archivo '{payload.source_file_path}' no existe en disco.")

        try:
            get_ingestor_for_file(src)
        except ValueError as exc:
            # Give specific skip message for GIF / Video before generic unsupported error
            decision_pre = await asyncio.to_thread(analyze_file_routing, src, check_image_blur=False)
            if decision_pre.should_skip and decision_pre.skip_reason:
                raise HTTPException(status_code=400, detail=decision_pre.skip_reason) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        decision = await asyncio.to_thread(analyze_file_routing, src, check_image_blur=True)
        if decision.should_skip:
            raise HTTPException(
                status_code=400,
                detail=decision.skip_reason or f"El archivo '{src.name}' no se procesa a Markdown.",
            )

        needs_ai_pool = (
            payload.processing_mode == ProcessingMode.AI_POOL
            and src.suffix.lower() in VISUAL_PIPELINE_EXTENSIONS
        )
        if needs_ai_pool and rt.pool.enabled_count() == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay proveedores de IA activos. Cambia a Procesamiento Local (PC) o habilita al menos una API key.",
            )

        safe_dpi = max(96, min(300, payload.dpi))
        effective_dpi = (
            max(safe_dpi, decision.recommended_dpi)
            if decision.tier.value == "best_cnn"
            else min(safe_dpi, decision.recommended_dpi)
            if decision.tier.value == "small"
            else safe_dpi
        )

        job_id = uuid.uuid4().hex[:12]
        out_md_path = _compute_local_file_output_md(src)
        try:
            return await rt.bus.dispatch(
                StartDocumentJobCommand(
                    storage=rt.storage,
                    engine=rt.engine,
                    job_id=job_id,
                    original_filename=src.name,
                    source_path=src,
                    execution_mode=payload.execution_mode,
                    processing_mode=payload.processing_mode,
                    dpi=effective_dpi,
                    output_markdown_path=out_md_path,
                    model_tier=decision.tier.value,
                    routing_reason=decision.routing_reason,
                )
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"No se pudo procesar el archivo '{src.name}': {exc}",
            ) from exc

    @app.get("/api/jobs/{job_id}", response_model=JobDetail, dependencies=auth_dep)
    async def get_job_detail(
        job_id: str,
        request: Request,
        include_placeholders: bool = Query(default=False),
    ) -> JobDetail:
        rt = _runtime(request)
        job = await rt.storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        pages = await rt.storage.list_pages(job_id)
        assembled = OrderedMarkdownAssembler.assemble(
            pages, job.total_pages, include_placeholders=include_placeholders
        )
        return JobDetail(job=job, pages=pages, assembled_markdown=assembled)

    @app.get("/api/jobs/{job_id}/events", dependencies=auth_dep)
    async def stream_job_events(job_id: str, request: Request) -> StreamingResponse:
        rt = _runtime(request)
        job = await rt.storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        return StreamingResponse(
            rt.events.subscribe(job_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/jobs/{job_id}/markdown", dependencies=auth_dep)
    async def get_job_markdown(
        job_id: str,
        request: Request,
        download: bool = Query(default=False),
        include_placeholders: bool = Query(default=False),
    ) -> PlainTextResponse:
        rt = _runtime(request)
        job = await rt.storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        pages = await rt.storage.list_pages(job_id)
        content = OrderedMarkdownAssembler.assemble(
            pages, job.total_pages, include_placeholders=include_placeholders
        )
        headers: dict[str, str] = {}
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{job.output_filename}"'
        return PlainTextResponse(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    @app.get("/api/jobs/{job_id}/pages/{page_number}/image", dependencies=auth_dep)
    async def get_page_image(
        job_id: str, page_number: int, request: Request
    ) -> FileResponse:
        rt = _runtime(request)
        page = await rt.storage.get_page(job_id, page_number)
        if page is None or not page.image_path:
            raise HTTPException(status_code=404, detail="Imagen de página aún no disponible")
        path = Path(page.image_path)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Archivo de imagen no encontrado en disco")
        return FileResponse(path)

    @app.get("/api/jobs/{job_id}/pages/{page_number}/markdown", dependencies=auth_dep)
    async def get_page_markdown(
        job_id: str,
        page_number: int,
        request: Request,
        download: bool = Query(default=False),
    ) -> PlainTextResponse:
        rt = _runtime(request)
        page = await rt.storage.get_page(job_id, page_number)
        if page is None:
            raise HTTPException(status_code=404, detail="Página no encontrada")
        headers: dict[str, str] = {}
        if download:
            headers["Content-Disposition"] = (
                f'attachment; filename="page_{page_number:04d}.md"'
            )
        return PlainTextResponse(
            content=page.markdown_content,
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    @app.post("/api/jobs/{job_id}/pages/{page_number}/retry", dependencies=auth_dep)
    async def retry_page(
        job_id: str, page_number: int, request: Request
    ) -> dict[str, str]:
        rt = _runtime(request)
        job = await rt.storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        asyncio.create_task(
            rt.bus.dispatch(
                RetryPageCommand(engine=rt.engine, job_id=job_id, page_number=page_number)
            )
        )
        return {"status": "retrying"}

    @app.post("/api/jobs/{job_id}/cancel", dependencies=auth_dep)
    async def cancel_job(job_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        cancelled = await rt.bus.dispatch(
            CancelJobCommand(engine=rt.engine, job_id=job_id)
        )
        return {"cancelled": cancelled}

    @app.post("/api/jobs/{job_id}/open-folder", dependencies=auth_dep)
    async def open_job_folder(
        job_id: str,
        request: Request,
        target: str = Query(default="output"),
    ) -> dict[str, object]:
        rt = _runtime(request)
        job = await rt.storage.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        raw_path = job.source_path if target == "source" else job.output_markdown_path
        target_path = Path(raw_path)
        if not target_path.exists():
            # Fallback to parent folder if file was not written yet
            if target_path.parent.exists():
                target_path = target_path.parent
            else:
                raise HTTPException(status_code=404, detail="La carpeta del documento no existe en disco")
        try:
            opened_folder = _open_path_in_os(target_path, select_file=target_path.is_file())
            return {"opened": True, "path": str(opened_folder), "file_path": str(target_path)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"No se pudo abrir la carpeta: {exc}") from exc

    @app.delete("/api/jobs/{job_id}", dependencies=auth_dep)
    async def delete_job_endpoint(job_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        if job_id in rt.engine.active_job_ids():
            raise HTTPException(status_code=409, detail="El trabajo está en curso. Cancélalo primero.")
        deleted = await rt.storage.delete_job(job_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado")
        await rt.events.publish("recent", "conversions_cleared", {"job_id": job_id})
        return {"deleted": True}

    # ── Folder Batch Scanner & Ordered Message Queue (<carpeta> -> <carpeta>_md) ──

    @app.post("/api/folders/scan", response_model=FolderScanResponse, dependencies=auth_dep)
    async def scan_folder_endpoint(payload: FolderScanRequest) -> FolderScanResponse:
        src = Path(payload.source_folder_path.strip())
        out = Path(payload.output_folder_path.strip()) if payload.output_folder_path else None
        try:
            scan, _planned, _dirs = await asyncio.to_thread(plan_folder_scan, src, out)
            return scan
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/folders/process",
        response_model=FolderBatchRecord,
        status_code=201,
        dependencies=auth_dep,
    )
    async def start_local_folder_batch(
        payload: FolderBatchCreateRequest, request: Request
    ) -> FolderBatchRecord:
        rt = _runtime(request)
        if payload.processing_mode == ProcessingMode.AI_POOL and rt.pool.enabled_count() == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay proveedores de IA activos. Cambia a Procesamiento Local (PC) o habilita una API key.",
            )
        src = Path(payload.source_folder_path.strip())
        out = Path(payload.output_folder_path.strip()) if payload.output_folder_path else None
        try:
            return await rt.folder_queue.enqueue_local_folder(
                source_folder=src,
                output_folder=out,
                is_local_disk_output=True,
                processing_mode=payload.processing_mode,
                execution_mode=payload.execution_mode,
                dpi=payload.dpi,
                local_ocr_enabled=payload.local_ocr_enabled,
                local_include_ascii=payload.local_include_ascii,
                queue_concurrency=payload.queue_concurrency,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post(
        "/api/folders/upload",
        response_model=FolderBatchRecord,
        status_code=201,
        dependencies=auth_dep,
    )
    async def upload_folder_batch(
        request: Request,
        files: list[UploadFile] = File(...),
        relative_paths: list[str] = Form(default=[]),
        folder_name: str = Form(default="carpeta"),
        processing_mode: ProcessingMode = Form(default=ProcessingMode.LOCAL),
        execution_mode: ExecutionMode = Form(default=ExecutionMode.POOL),
        dpi: int = Form(default=160),
        local_ocr_enabled: bool = Form(default=True),
        local_include_ascii: bool = Form(default=True),
        queue_concurrency: int = Form(default=1),
    ) -> FolderBatchRecord:
        rt = _runtime(request)
        if not files:
            raise HTTPException(status_code=400, detail="No se recibieron archivos de la carpeta.")
        if processing_mode == ProcessingMode.AI_POOL and rt.pool.enabled_count() == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay proveedores de IA activos. Cambia a Procesamiento Local (PC) o habilita una API key.",
            )

        clean_folder_name = sanitize_filename(folder_name or "carpeta").rstrip(".") or "carpeta"
        staging_id = uuid.uuid4().hex[:12]
        stage_root = rt.storage.batch_dir(staging_id)
        src_root = stage_root / clean_folder_name
        out_root = stage_root / f"{clean_folder_name}_md"
        src_root.mkdir(parents=True, exist_ok=True)

        for idx, upload in enumerate(files):
            raw_rel = relative_paths[idx] if idx < len(relative_paths) else (upload.filename or f"archivo_{idx + 1}")
            # Strip leading folder_name/ prefix if webkitRelativePath included it
            norm_rel = raw_rel.replace("\\", "/").lstrip("/")
            if norm_rel.startswith(f"{folder_name}/"):
                norm_rel = norm_rel[len(folder_name) + 1 :]
            elif "/" in norm_rel and norm_rel.split("/", 1)[0] == clean_folder_name:
                norm_rel = norm_rel.split("/", 1)[1]

            rel_subpath = _safe_relative_subpath(norm_rel, upload.filename or f"archivo_{idx + 1}")
            dest_path = src_root / rel_subpath
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with dest_path.open("wb") as out_f:
                while chunk := await upload.read(1024 * 1024):
                    out_f.write(chunk)
            await upload.close()

        try:
            return await rt.folder_queue.enqueue_local_folder(
                source_folder=src_root,
                output_folder=out_root,
                is_local_disk_output=False,
                processing_mode=processing_mode,
                execution_mode=execution_mode,
                dpi=max(96, min(300, dpi)),
                local_ocr_enabled=local_ocr_enabled,
                local_include_ascii=local_include_ascii,
                queue_concurrency=max(1, min(4, queue_concurrency)),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/folders", response_model=list[FolderBatchRecord], dependencies=auth_dep)
    async def list_folder_batches(
        request: Request, limit: int = Query(default=30, ge=1, le=200)
    ) -> list[FolderBatchRecord]:
        rt = _runtime(request)
        return await rt.storage.list_folder_batches(limit=limit)

    @app.get("/api/folders/{batch_id}", response_model=FolderBatchDetail, dependencies=auth_dep)
    async def get_folder_batch_detail(batch_id: str, request: Request) -> FolderBatchDetail:
        rt = _runtime(request)
        batch = await rt.storage.get_folder_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        items = await rt.storage.list_batch_items(batch_id)
        return FolderBatchDetail(batch=batch, items=items)

    @app.get("/api/folders/{batch_id}/events", dependencies=auth_dep)
    async def stream_folder_batch_events(batch_id: str, request: Request) -> StreamingResponse:
        rt = _runtime(request)
        batch = await rt.storage.get_folder_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        return StreamingResponse(
            rt.events.subscribe(f"batch:{batch_id}"),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/folders/{batch_id}/cancel", dependencies=auth_dep)
    async def cancel_folder_batch(batch_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        cancelled = await rt.folder_queue.cancel_batch(batch_id)
        return {"cancelled": cancelled}

    @app.post(
        "/api/folders/{batch_id}/items/{item_id}/retry",
        response_model=FolderBatchItemRecord,
        dependencies=auth_dep,
    )
    async def retry_folder_batch_item(
        batch_id: str, item_id: str, request: Request
    ) -> FolderBatchItemRecord:
        rt = _runtime(request)
        try:
            return await rt.folder_queue.retry_item(batch_id, item_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/folders/{batch_id}/items/{item_id}/markdown", dependencies=auth_dep)
    async def get_folder_item_markdown(
        batch_id: str,
        item_id: str,
        request: Request,
        download: bool = Query(default=False),
    ) -> PlainTextResponse:
        rt = _runtime(request)
        item = await rt.storage.get_batch_item(item_id)
        if item is None or item.batch_id != batch_id:
            raise HTTPException(status_code=404, detail="Archivo no encontrado en el lote")
        out_path = Path(item.output_path)
        if not out_path.exists():
            raise HTTPException(status_code=404, detail="Archivo .md aún no disponible en disco")
        content = out_path.read_text(encoding="utf-8", errors="replace")
        headers: dict[str, str] = {}
        if download:
            headers["Content-Disposition"] = f'attachment; filename="{item.output_filename}"'
        return PlainTextResponse(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers=headers,
        )

    @app.get("/api/folders/{batch_id}/download-zip", dependencies=auth_dep)
    async def download_folder_batch_zip(batch_id: str, request: Request) -> Response:
        rt = _runtime(request)
        batch = await rt.storage.get_folder_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        out_folder = Path(batch.output_folder_path)
        if not out_folder.exists():
            raise HTTPException(status_code=404, detail="La carpeta de salida aún no existe")
        archive_root = out_folder.name or f"{batch.folder_name}_md"
        zip_bytes = await asyncio.to_thread(
            FolderBatchQueue.build_output_zip_bytes, out_folder, archive_root
        )
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{archive_root}.zip"',
            },
        )

    @app.post("/api/folders/{batch_id}/open-output", dependencies=auth_dep)
    async def open_folder_batch_output(batch_id: str, request: Request) -> dict[str, object]:
        rt = _runtime(request)
        batch = await rt.storage.get_folder_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        out_folder = Path(batch.output_folder_path)
        if not out_folder.exists():
            raise HTTPException(status_code=404, detail="La carpeta de salida no existe en disco")
        try:
            opened = _open_path_in_os(out_folder, select_file=False)
            return {"opened": True, "path": str(opened)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"No se pudo abrir la carpeta: {exc}") from exc

    @app.post("/api/folders/{batch_id}/open-source", dependencies=auth_dep)
    async def open_folder_batch_source(batch_id: str, request: Request) -> dict[str, object]:
        rt = _runtime(request)
        batch = await rt.storage.get_folder_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        src_folder = Path(batch.source_folder_path)
        if not src_folder.exists():
            raise HTTPException(status_code=404, detail="La carpeta de origen no existe en disco")
        try:
            opened = _open_path_in_os(src_folder, select_file=False)
            return {"opened": True, "path": str(opened)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"No se pudo abrir la carpeta de origen: {exc}") from exc

    @app.post("/api/folders/{batch_id}/items/{item_id}/open-folder", dependencies=auth_dep)
    async def open_folder_item_location(
        batch_id: str,
        item_id: str,
        request: Request,
        target: str = Query(default="output"),
    ) -> dict[str, object]:
        rt = _runtime(request)
        item = await rt.storage.get_batch_item(item_id)
        if item is None or item.batch_id != batch_id:
            raise HTTPException(status_code=404, detail="Archivo no encontrado en el lote")
        raw_path = item.source_path if target == "source" else item.output_path
        target_path = Path(raw_path)
        if not target_path.exists():
            if target_path.parent.exists():
                target_path = target_path.parent
            else:
                raise HTTPException(status_code=404, detail="La ruta del archivo no existe en disco")
        try:
            opened = _open_path_in_os(target_path, select_file=target_path.is_file())
            return {"opened": True, "path": str(opened), "file_path": str(target_path)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"No se pudo abrir la carpeta: {exc}") from exc

    @app.delete("/api/folders/{batch_id}", dependencies=auth_dep)
    async def delete_folder_batch_endpoint(batch_id: str, request: Request) -> dict[str, bool]:
        rt = _runtime(request)
        if batch_id in rt.folder_queue.active_batch_ids():
            raise HTTPException(status_code=409, detail="El lote está en curso. Cancélalo primero.")
        deleted = await rt.storage.delete_folder_batch(batch_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Lote de carpeta no encontrado")
        await rt.events.publish("recent", "conversions_cleared", {"batch_id": batch_id})
        return {"deleted": True}

    # ── Clear Old Conversions (Pantalla limpia sin borrar _md del usuario) ────

    @app.post("/api/conversions/clear", response_model=ClearConversionsResponse, dependencies=auth_dep)
    async def clear_old_conversions(
        request: Request,
        payload: ClearConversionsRequest | None = None,
    ) -> ClearConversionsResponse:
        rt = _runtime(request)
        scope = (payload.scope if payload else "all").strip().lower()
        if scope not in {"all", "batches", "jobs"}:
            scope = "all"
        stats = await rt.storage.clear_conversions(
            scope=scope,
            active_batch_ids=rt.folder_queue.active_batch_ids(),
            active_job_ids=rt.engine.active_job_ids(),
        )
        await rt.events.publish("recent", "conversions_cleared", stats)
        return ClearConversionsResponse(**stats)

    # ── Recent Converted Markdown Feed (Quick-Look Review) ────────────────────

    @app.get("/api/recent-markdown", response_model=list[RecentMarkdownItem], dependencies=auth_dep)
    async def list_recent_markdown(
        request: Request, limit: int = Query(default=30, ge=1, le=100)
    ) -> list[RecentMarkdownItem]:
        rt = _runtime(request)
        return await rt.storage.list_recent_markdown(limit=limit)

    @app.get("/api/events/recent", dependencies=auth_dep)
    async def stream_recent_events(request: Request) -> StreamingResponse:
        rt = _runtime(request)
        return StreamingResponse(
            rt.events.subscribe("recent"),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── Fallback Frontend Hosting (also works decoupled on port 5173) ──────────

    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "index.html")

        @app.get("/styles.css", include_in_schema=False)
        async def serve_styles() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "styles.css")

        @app.get("/config.js", include_in_schema=False)
        async def serve_config_js() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "config.js")

        @app.get("/app.js", include_in_schema=False)
        async def serve_app_js() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "app.js")

    return app


app = create_app()


def run() -> None:
    cfg = Settings()
    uvicorn.run("backend.main:app", host=cfg.app_host, port=cfg.app_port, reload=False)
