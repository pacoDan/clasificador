from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend.adapters.source_adapters import get_ingestor_for_file, supported_extensions
from backend.ai.pool import AIProviderPool
from backend.ai.providers import AIProviderClient
from backend.commands import (
    CancelJobCommand,
    CommandBus,
    CreateClientApiKeyCommand,
    CreateProviderCommand,
    DeleteProviderCommand,
    RetryPageCommand,
    RevokeClientApiKeyCommand,
    StartDocumentJobCommand,
    UpdateProviderCommand,
)
from backend.config import Settings
from backend.models import (
    AIProviderCreate,
    AIProviderPublic,
    AIProviderUpdate,
    ClientApiKeyCreate,
    ClientApiKeyCreated,
    ClientApiKeyPublic,
    ExecutionMode,
    JobDetail,
    JobRecord,
)
from backend.pipeline.assembler import OrderedMarkdownAssembler
from backend.pipeline.engine import PipelineEngine
from backend.pipeline.events import EventBus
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
    bus: CommandBus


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
        bus = CommandBus()

        app.state.runtime = AppRuntime(
            settings=cfg,
            storage=storage,
            pool=pool,
            client=client,
            events=events,
            engine=engine,
            bus=bus,
        )
        try:
            yield
        finally:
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
        return {
            "status": "ok",
            "enabled_providers": rt.pool.enabled_count(),
            "total_concurrency_capacity": rt.pool.total_capacity(),
            "supported_extensions": list(supported_extensions()),
            "require_client_api_key": rt.settings.require_client_api_key,
        }

    @app.get("/api/capabilities", dependencies=auth_dep)
    async def capabilities(request: Request) -> dict[str, object]:
        """Self-describing endpoint so future alternative frontends can discover capabilities."""
        rt = _runtime(request)
        return {
            "api_version": "0.2.0",
            "patterns": ["Adapter (AIProviderAdapter, DocumentSourceAdapter, MarkdownDiagramNormalizer)", "Command (CommandBus)"],
            "execution_modes": [m.value for m in ExecutionMode],
            "registered_ai_adapters": [k.value for k in rt.client.registry.registered_kinds()],
            "supported_extensions": list(supported_extensions()),
            "require_client_api_key": rt.settings.require_client_api_key,
            "diagram_rules": {
                "uml_diagrams": "plantuml (@startuml...@enduml)",
                "non_uml_graphics": "ascii art inside ```ascii``` code blocks",
            },
            "endpoints": {
                "providers": "/api/providers",
                "client_keys": "/api/client-keys",
                "jobs": "/api/jobs",
                "job_sse": "/api/jobs/{job_id}/events",
                "job_markdown": "/api/jobs/{job_id}/markdown",
                "openapi_docs": "/docs",
            },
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
        created = await rt.bus.dispatch(
            CreateProviderCommand(storage=rt.storage, pool=rt.pool, payload=payload)
        )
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
        updated = await rt.bus.dispatch(
            UpdateProviderCommand(
                storage=rt.storage,
                pool=rt.pool,
                provider_id=provider_id,
                payload=payload,
            )
        )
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
        dpi: int = Form(default=160),
    ) -> JobRecord:
        rt = _runtime(request)

        if rt.pool.enabled_count() == 0:
            raise HTTPException(
                status_code=400,
                detail="No hay proveedores de IA activos. Agrega o habilita al menos una API key primero.",
            )

        safe_dpi = max(96, min(300, dpi))
        original_name = sanitize_filename(file.filename or "documento.pdf")
        job_id = uuid.uuid4().hex[:12]

        source_dir = rt.storage.job_source_dir(job_id)
        source_dir.mkdir(parents=True, exist_ok=True)
        source_path = source_dir / original_name

        try:
            get_ingestor_for_file(source_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        with source_path.open("wb") as out_file:
            while chunk := await file.read(1024 * 1024):
                out_file.write(chunk)
        await file.close()

        try:
            return await rt.bus.dispatch(
                StartDocumentJobCommand(
                    storage=rt.storage,
                    engine=rt.engine,
                    job_id=job_id,
                    original_filename=original_name,
                    source_path=source_path,
                    execution_mode=execution_mode,
                    dpi=safe_dpi,
                )
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"No se pudo procesar el documento '{original_name}': {exc}",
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
