from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from pgvector.sqlalchemy import Vector
from alembic import command
from alembic.config import Config
from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .platform_config import PlatformSettings


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TranslationJob(Base):
    __tablename__ = "translation_jobs"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key",
                                      name="uq_translation_jobs_tenant_idempotency"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    original_name: Mapped[str] = mapped_column(String(255))
    source_path: Mapped[str] = mapped_column(Text)
    source_sha256: Mapped[str] = mapped_column(String(64), index=True)
    source_language: Mapped[str] = mapped_column(String(80), default="Auto")
    target_language: Mapped[str] = mapped_column(String(80), default="Vietnamese")
    max_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    selected_pages: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(120), default="default", index=True)
    created_by: Mapped[str] = mapped_column(String(200), default="local-user")
    source_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    error_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_pdf: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_markdown: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_report: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_pdf_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_markdown_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    release_report_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_ready: Mapped[bool] = mapped_column(Boolean, default=False)
    progress_stage: Mapped[str] = mapped_column(String(80), default="queued")
    progress_current: Mapped[int] = mapped_column(Integer, default=0)
    progress_total: Mapped[int] = mapped_column(Integer, default=0)
    worker_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    rag_status: Mapped[str] = mapped_column(String(32), default="pending")
    rag_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    events: Mapped[list["JobEvent"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="JobEvent.id"
    )


class JobEvent(Base):
    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("translation_jobs.id", ondelete="CASCADE"), index=True)
    event: Mapped[str] = mapped_column(String(80))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    job: Mapped[TranslationJob] = relationship(back_populates="events")


class DocumentChunk(Base):
    __tablename__ = "document_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("translation_jobs.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(String(120), default="default", index=True)
    page_number: Mapped[int] = mapped_column(Integer, index=True)
    segment_id: Mapped[str] = mapped_column(String(120), index=True)
    source_text: Mapped[str] = mapped_column(Text)
    translated_text: Mapped[str] = mapped_column(Text)
    embedding_provider: Mapped[str] = mapped_column(String(80), default="local")
    embedding_model: Mapped[str] = mapped_column(String(160), default="feature-hash-v1")
    embedding_version: Mapped[str] = mapped_column(String(80), default="1")
    embedding: Mapped[list[float]] = mapped_column(
        Vector(256).with_variant(JSON(), "sqlite")
    )


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(120), index=True)
    created_by: Mapped[str] = mapped_column(String(200))
    job_id: Mapped[str | None] = mapped_column(
        ForeignKey("translation_jobs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(240), default="Document chat")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(20))
    content: Mapped[str] = mapped_column(Text)
    citations: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "cancelled"},
    "running": {"succeeded", "review_required", "failed"},
    "failed": {"queued", "cancelled"},
    "review_required": {"queued", "succeeded", "cancelled"},
    "succeeded": set(),
    "cancelled": set(),
}


class PlatformDatabase:
    def __init__(self, settings: PlatformSettings):
        self.settings = settings
        if settings.database_url.startswith("sqlite"):
            db_path = settings.database_url.partition("sqlite:///")[2]
            if db_path and db_path != ":memory:":
                Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
        self.engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)
        self.Session = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self) -> None:
        root = Path(__file__).resolve().parent.parent
        configuration = Config(str(root / "alembic.ini"))
        configuration.set_main_option("script_location", str(root / "migrations"))
        with self.engine.begin() as connection:
            if self.engine.dialect.name == "postgresql":
                # Transaction-scoped locking releases automatically on success or rollback.
                # Alembic's default version column is VARCHAR(32), while descriptive revision
                # identifiers in this project may be longer.
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext('document_ai_schema'))"
                ))
                connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                connection.execute(text(
                    "ALTER TABLE IF EXISTS alembic_version "
                    "ALTER COLUMN version_num TYPE VARCHAR(128)"
                ))
            configuration.attributes["connection"] = connection
            command.upgrade(configuration, "head")

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self.Session() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    def get_job(self, job_id: str) -> TranslationJob | None:
        with self.session() as session:
            return session.get(TranslationJob, job_id)

    def add_event(self, session: Session, job_id: str, event: str, **details: object) -> None:
        session.add(JobEvent(job_id=job_id, event=event, details=dict(details)))

    def transition(
        self,
        session: Session,
        job: TranslationJob,
        new_status: str,
        *,
        force: bool = False,
        **details: object,
    ) -> None:
        if not force and new_status not in ALLOWED_TRANSITIONS.get(job.status, set()):
            raise ValueError(f"Invalid job transition: {job.status} -> {new_status}")
        previous = job.status
        job.status = new_status
        job.updated_at = utc_now()
        if new_status == "running":
            job.started_at = utc_now()
            job.finished_at = None
            job.attempt_count += 1
            job.progress_stage = "starting"
        if new_status in {"succeeded", "review_required", "failed", "cancelled"}:
            job.finished_at = utc_now()
            job.worker_id = None
            job.heartbeat_at = None
            job.lease_expires_at = None
        if new_status == "queued":
            job.worker_id = None
            job.heartbeat_at = None
            job.lease_expires_at = None
        self.add_event(session, job.id, "status_changed", previous=previous, status=new_status, **details)

    def claim_job(
        self,
        job_id: str | None = None,
        *,
        worker_id: str = "local-worker",
        lease_seconds: int = 300,
    ) -> TranslationJob | None:
        """Atomically claim one queued job. PostgreSQL uses a row lock with SKIP LOCKED."""
        with self.session() as session:
            statement = select(TranslationJob).where(TranslationJob.status == "queued")
            if job_id:
                statement = statement.where(TranslationJob.id == job_id)
            statement = statement.order_by(TranslationJob.created_at).limit(1)
            if self.engine.dialect.name == "postgresql":
                statement = statement.with_for_update(skip_locked=True)
            job = session.scalar(statement)
            if job is None:
                return None
            self.transition(session, job, "running")
            now = utc_now()
            job.worker_id = worker_id
            job.heartbeat_at = now
            job.lease_expires_at = now + timedelta(seconds=max(30, lease_seconds))
            session.flush()
            return job

    def heartbeat(self, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        with self.session() as session:
            job = session.get(TranslationJob, job_id)
            if job is None or job.status != "running" or job.worker_id != worker_id:
                return False
            now = utc_now()
            job.heartbeat_at = now
            job.lease_expires_at = now + timedelta(seconds=max(30, lease_seconds))
            job.updated_at = now
            return True

    def update_progress(
        self, job_id: str, worker_id: str, stage: str, current: int, total: int
    ) -> bool:
        with self.session() as session:
            job = session.get(TranslationJob, job_id)
            if job is None or job.status != "running" or job.worker_id != worker_id:
                return False
            job.progress_stage = stage[:80]
            job.progress_current = max(0, current)
            job.progress_total = max(0, total)
            job.updated_at = utc_now()
            return True

    def recover_stale_jobs(self) -> list[str]:
        now = utc_now()
        recovered: list[str] = []
        with self.session() as session:
            statement = select(TranslationJob).where(
                TranslationJob.status == "running",
                TranslationJob.lease_expires_at.is_not(None),
                TranslationJob.lease_expires_at < now,
            )
            if self.engine.dialect.name == "postgresql":
                statement = statement.with_for_update(skip_locked=True)
            for job in session.scalars(statement):
                previous_worker = job.worker_id
                self.transition(
                    session, job, "queued", force=True,
                    reason="worker_lease_expired", previous_worker=previous_worker,
                )
                job.progress_stage = "recovered"
                recovered.append(job.id)
        return recovered

    def request_cancel(self, job_id: str) -> TranslationJob:
        with self.session() as session:
            job = session.get(TranslationJob, job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status == "queued":
                job.cancel_requested = True
                self.transition(session, job, "cancelled", reason="cancelled_before_start")
            elif job.status == "running":
                job.cancel_requested = True
                self.add_event(session, job.id, "cancellation_requested", worker_id=job.worker_id)
            else:
                raise ValueError(f"Job in status {job.status} cannot be cancelled.")
            return job

    def is_cancel_requested(self, job_id: str) -> bool:
        with self.session() as session:
            job = session.get(TranslationJob, job_id)
            return bool(job and job.cancel_requested)
