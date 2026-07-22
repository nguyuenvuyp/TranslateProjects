from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
import uuid
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from .config import Settings
from .platform_config import PlatformSettings
from .platform_db import JobEvent, PlatformDatabase, TranslationJob
from .platform_queue import JobQueue
from .platform_service import PlatformService
from .rag import RagService
from .embeddings import build_embedding_provider
from .auth import Authenticator, Principal
from .analytics import analytics_summary
from .chat import ChatService
from .observability import configure_observability
from .controls import MalwareScanner, RateLimiter
from .production_readiness import enforce_production_readiness


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    original_name: str
    source_sha256: str
    target_language: str
    max_pages: int | None
    selected_pages: list[int] | None
    tenant_id: str
    created_by: str
    status: str
    attempt_count: int
    error_type: str | None
    error_message: str | None
    output_pdf: str | None
    output_markdown: str | None
    release_report: str | None
    final_ready: bool
    progress_stage: str
    progress_current: int
    progress_total: int
    worker_id: str | None
    heartbeat_at: datetime | None
    lease_expires_at: datetime | None
    cancel_requested: bool
    rag_status: str
    rag_error: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event: str
    details: dict
    created_at: datetime


class RagQuery(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    job_id: str | None = None
    top_k: int = Field(default=5, ge=1, le=20)
    generate_answer: bool = False


class ChatSessionCreate(BaseModel):
    job_id: str | None = None
    title: str = Field(default="Document chat", max_length=240)


class ChatMessageRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    generate_answer: bool = True


def parse_pages(value: str | None) -> list[int] | None:
    if not value or not value.strip():
        return None
    try:
        return list(dict.fromkeys(int(part.strip()) for part in value.split(",")))
    except ValueError as error:
        raise HTTPException(422, "pages must be comma-separated one-based integers") from error


def create_app(platform_settings: PlatformSettings | None = None) -> FastAPI:
    settings = platform_settings or PlatformSettings.load()
    production_readiness = enforce_production_readiness(settings)
    database = PlatformDatabase(settings)
    queue = JobQueue(settings)
    service = PlatformService(settings, database, queue)
    rag = RagService(
        database, settings.rag_embedding_dim, provider=build_embedding_provider(settings)
    )
    authenticator = Authenticator(settings)
    chat_service = ChatService(database, rag)
    rate_limiter = RateLimiter(settings)
    malware_scanner = MalwareScanner(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        yield
        database.engine.dispose()

    app = FastAPI(
        title="Document AI Platform",
        version="1.0.0",
        description="API and control plane around the resumable translation harness.",
        lifespan=lifespan,
    )
    app.state.platform_settings = settings
    app.state.database = database
    app.state.queue = queue
    app.state.service = service
    app.state.rag = rag
    app.state.chat_service = chat_service
    app.state.production_readiness = production_readiness

    def current_principal(
        authorization: Annotated[str | None, Header()] = None,
        x_api_key: Annotated[str | None, Header()] = None,
        x_tenant_id: Annotated[str | None, Header()] = None,
        x_user_id: Annotated[str | None, Header()] = None,
    ) -> Principal:
        try:
            principal = authenticator.authenticate(
                authorization=authorization, api_key=x_api_key,
                tenant_id=x_tenant_id, user_id=x_user_id,
            )
            identity = f"{principal.tenant_id}:{principal.subject}"
            if not rate_limiter.allow(identity):
                raise HTTPException(429, "request rate limit exceeded")
            return principal
        except PermissionError as error:
            raise HTTPException(401, str(error)) from error
        except (RuntimeError, ValueError) as error:
            raise HTTPException(503, str(error)) from error

    def require_roles(*roles: str):
        def dependency(principal: Principal = Depends(current_principal)) -> Principal:
            if not principal.has_any_role(*roles):
                raise HTTPException(403, "insufficient role")
            return principal
        return dependency

    def accessible_job(job_id: str, principal: Principal) -> TranslationJob:
        job = database.get_job(job_id)
        if job is None or (
            "platform_admin" not in principal.roles and job.tenant_id != principal.tenant_id
        ):
            raise HTTPException(404, "job not found")
        return job

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready() -> dict[str, object]:
        try:
            with database.session() as session:
                session.execute(text("SELECT 1"))
            db_ready = True
        except Exception:
            db_ready = False
        redis_ready = queue.ping()
        storage_ready = service.storage.ready()
        malware_scanner_ready = malware_scanner.ready()
        if not db_ready or not storage_ready or not malware_scanner_ready:
            unavailable = [name for name, value in {
                "database": db_ready,
                "storage": storage_ready,
                "malware_scanner": malware_scanner_ready,
            }.items() if not value]
            raise HTTPException(503, f"required dependency unavailable: {', '.join(unavailable)}")
        return {"status": "ready", "database": db_ready, "queue": queue.backend,
                "redis": redis_ready, "storage": service.storage.backend,
                "storage_ready": storage_ready,
                "malware_scanner_ready": malware_scanner_ready}

    @app.get("/chat", response_class=HTMLResponse, include_in_schema=False)
    def chat_ui() -> HTMLResponse:
        page = Path(__file__).resolve().parent / "static" / "chat.html"
        return HTMLResponse(page.read_text(encoding="utf-8"))

    @app.get("/ops", response_class=HTMLResponse, include_in_schema=False)
    def operations_ui() -> HTMLResponse:
        page = Path(__file__).resolve().parent / "static" / "ops.html"
        return HTMLResponse(page.read_text(encoding="utf-8"))

    @app.post("/v1/jobs", response_model=JobResponse, status_code=202)
    async def create_job(
        file: Annotated[UploadFile, File(description="Source PDF")],
        source_language: Annotated[str, Form()] = "Auto",
        target_language: Annotated[str, Form()] = "Vietnamese",
        max_pages: Annotated[int | None, Form(ge=1)] = None,
        pages: Annotated[str | None, Form(description="Comma-separated source pages")] = None,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
        principal: Principal = Depends(require_roles("operator", "tenant_admin")),
    ) -> TranslationJob:
        content = await file.read(settings.max_upload_bytes + 1)
        try:
            malware_scanner.scan(content)
            return service.create_job(
                filename=file.filename or "document.pdf",
                content=content,
                source_language=source_language,
                target_language=target_language,
                max_pages=max_pages,
                selected_pages=parse_pages(pages),
                idempotency_key=idempotency_key,
                tenant_id=principal.tenant_id,
                created_by=principal.subject,
            )
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from error

    @app.get("/v1/jobs", response_model=list[JobResponse])
    def list_jobs(
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> list[TranslationJob]:
        tenant = None if "platform_admin" in principal.roles else principal.tenant_id
        return service.list_jobs(limit, tenant_id=tenant)

    @app.get("/v1/jobs/{job_id}", response_model=JobResponse)
    def get_job(
        job_id: str,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> TranslationJob:
        return accessible_job(job_id, principal)

    @app.get("/v1/jobs/{job_id}/events", response_model=list[EventResponse])
    def get_events(
        job_id: str,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> list[JobEvent]:
        accessible_job(job_id, principal)
        with database.session() as session:
            return list(session.scalars(
                select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.id)
            ))

    @app.post("/v1/jobs/{job_id}/retry", response_model=JobResponse, status_code=202)
    def retry_job(
        job_id: str,
        principal: Principal = Depends(require_roles("operator", "tenant_admin")),
    ) -> TranslationJob:
        accessible_job(job_id, principal)
        try:
            return service.retry_job(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.post("/v1/jobs/{job_id}/cancel", response_model=JobResponse)
    def cancel_job(
        job_id: str,
        principal: Principal = Depends(require_roles("operator", "tenant_admin")),
    ) -> TranslationJob:
        accessible_job(job_id, principal)
        try:
            return service.cancel_job(job_id)
        except KeyError as error:
            raise HTTPException(404, "job not found") from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/v1/jobs/{job_id}/artifacts/{kind}")
    def artifact(
        job_id: str, kind: str,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> Response:
        job = accessible_job(job_id, principal)
        paths = {"pdf": job.output_pdf, "markdown": job.output_markdown,
                 "release-report": job.release_report}
        keys = {"pdf": job.output_pdf_object_key,
                "markdown": job.output_markdown_object_key,
                "release-report": job.release_report_object_key}
        if kind not in paths:
            raise HTTPException(404, "unknown artifact kind")
        key = keys[kind]
        if key:
            local_object = service.storage.local_path(key)
            if local_object:
                return FileResponse(local_object, filename=local_object.name)
            url = service.storage.presigned_download(key)
            if url:
                return RedirectResponse(url, status_code=307)
            download = settings.root / ".platform" / "downloads" / f"{uuid.uuid4()}-{kind}"
            try:
                service.storage.download_file(key, download)
            except (FileNotFoundError, ValueError):
                raise HTTPException(404, "artifact is not available")
            media = {"pdf": "application/pdf", "markdown": "text/markdown",
                     "release-report": "application/json"}[kind]
            return FileResponse(
                download, media_type=media, filename=f"{job.id}-{kind}",
                background=BackgroundTask(download.unlink, missing_ok=True),
            )
        path = Path(paths[kind] or "")
        if not path.is_file():
            raise HTTPException(404, "artifact is not available")
        media = {"pdf": "application/pdf", "markdown": "text/markdown",
                 "release-report": "application/json"}[kind]
        return FileResponse(path, media_type=media, filename=path.name)

    @app.post("/v1/rag/query")
    def rag_query(
        query: RagQuery,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> dict[str, object]:
        if query.job_id:
            job = accessible_job(query.job_id, principal)
            if not job.final_ready:
                raise HTTPException(409, "only final-ready documents may be queried")
        passages = rag.retrieve(
            query.question, job_id=query.job_id,
            tenant_id=principal.tenant_id, top_k=query.top_k,
        )
        payload: dict[str, object] = {
            "question": query.question,
            "passages": [item.__dict__ for item in passages],
        }
        if query.generate_answer:
            llm_settings = Settings.load(require_key=True)
            payload["answer"] = rag.answer(query.question, passages, llm_settings).model_dump()
        return payload

    @app.post("/v1/chat/sessions", status_code=201)
    def create_chat_session(
        request: ChatSessionCreate,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> dict[str, object]:
        try:
            chat = chat_service.create_session(
                tenant_id=principal.tenant_id, created_by=principal.subject,
                job_id=request.job_id, title=request.title,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        return {"id": chat.id, "job_id": chat.job_id, "title": chat.title}

    @app.get("/v1/chat/sessions/{session_id}")
    def get_chat_session(
        session_id: str,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> dict[str, object]:
        try:
            chat, messages = chat_service.get_session(session_id, principal.tenant_id)
        except KeyError as error:
            raise HTTPException(404, "chat session not found") from error
        return {
            "id": chat.id, "job_id": chat.job_id, "title": chat.title,
            "messages": [{"role": item.role, "content": item.content,
                          "citations": item.citations} for item in messages],
        }

    @app.post("/v1/chat/sessions/{session_id}/messages")
    def send_chat_message(
        session_id: str,
        request: ChatMessageRequest,
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> dict[str, object]:
        try:
            _, assistant, passages = chat_service.send_message(
                session_id=session_id, tenant_id=principal.tenant_id,
                question=request.question, generate_answer=request.generate_answer,
            )
        except KeyError as error:
            raise HTTPException(404, "chat session not found") from error
        return {"answer": assistant.content, "citations": assistant.citations,
                "passages": passages}

    @app.get("/v1/analytics/summary")
    def get_analytics_summary(
        principal: Principal = Depends(require_roles("viewer", "operator", "tenant_admin")),
    ) -> dict[str, object]:
        tenant = None if "platform_admin" in principal.roles else principal.tenant_id
        return analytics_summary(database, tenant)

    configure_observability(app, settings, database)

    return app


app = create_app()
