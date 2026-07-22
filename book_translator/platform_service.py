from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pymupdf
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .config import Settings
from .models import BookJob
from .operations import DocumentRunLock
from .pipeline import TranslationPipeline
from .harness import HarnessRuntime
from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase, TranslationJob
from .platform_queue import JobQueue
from .rag import RagService
from .embeddings import build_embedding_provider
from .storage import ObjectStorage, build_object_storage


class JobCancelled(RuntimeError):
    pass


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).name).strip(".-")
    return cleaned[:180] or "document.pdf"


def selected_pages_pdf(root: Path, source: Path, pages: list[int], job_id: str) -> Path:
    ordered = list(dict.fromkeys(pages))
    with pymupdf.open(source) as original:
        invalid = [page for page in ordered if not 1 <= page <= len(original)]
        if invalid:
            raise ValueError(f"Pages must be between 1 and {len(original)}: {invalid}")
        destination = root / ".platform" / "selected" / f"{job_id}.pdf"
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".tmp.pdf")
        subset = pymupdf.open()
        try:
            for page_number in ordered:
                subset.insert_pdf(original, from_page=page_number - 1, to_page=page_number - 1)
            subset.save(temporary, garbage=4, deflate=True)
        finally:
            subset.close()
        temporary.replace(destination)
    return destination


class PlatformService:
    def __init__(self, settings: PlatformSettings, database: PlatformDatabase, queue: JobQueue):
        self.settings = settings
        self.database = database
        self.queue = queue
        self.storage: ObjectStorage = build_object_storage(settings)

    def create_job(
        self,
        *,
        filename: str,
        content: bytes,
        source_language: str = "Auto",
        target_language: str = "Vietnamese",
        max_pages: int | None = None,
        selected_pages: list[int] | None = None,
        idempotency_key: str | None = None,
        tenant_id: str = "default",
        created_by: str = "local-user",
    ) -> TranslationJob:
        if not content.startswith(b"%PDF-"):
            raise ValueError("The uploaded file is not a PDF.")
        if not content or len(content) > self.settings.max_upload_bytes:
            raise ValueError(f"PDF exceeds the {self.settings.max_upload_bytes}-byte upload limit.")
        if max_pages is not None and max_pages < 1:
            raise ValueError("max_pages must be at least 1.")
        if selected_pages and max_pages is not None:
            raise ValueError("Use selected_pages or max_pages, not both.")
        if selected_pages and any(page < 1 for page in selected_pages):
            raise ValueError("Selected pages are one-based positive integers.")
        normalized_pages = list(dict.fromkeys(selected_pages)) if selected_pages else None
        normalized_source = source_language.strip() or "Auto"
        normalized_target = target_language.strip() or "Vietnamese"
        source_sha256 = hashlib.sha256(content).hexdigest()
        request_fingerprint = hashlib.sha256(json.dumps({
            "source_sha256": source_sha256,
            "source_language": normalized_source,
            "target_language": normalized_target,
            "max_pages": max_pages,
            "selected_pages": normalized_pages,
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        normalized_key = (idempotency_key or "").strip() or None
        if normalized_key and len(normalized_key) > 200:
            raise ValueError("Idempotency-Key must not exceed 200 characters.")
        if normalized_key:
            with self.database.session() as session:
                existing = session.scalar(select(TranslationJob).where(
                    TranslationJob.tenant_id == tenant_id,
                    TranslationJob.idempotency_key == normalized_key
                ))
                if existing is not None:
                    if existing.request_fingerprint != request_fingerprint:
                        raise ValueError("Idempotency-Key was already used with a different request.")
                    self.database.add_event(session, existing.id, "idempotency_replayed")
                    return existing

        with self.database.session() as session:
            active_jobs = session.scalar(select(func.count()).select_from(TranslationJob).where(
                TranslationJob.tenant_id == tenant_id,
                TranslationJob.status.in_({"queued", "running"}),
            )) or 0
        if active_jobs >= self.settings.max_active_jobs_per_tenant:
            raise ValueError(
                f"Tenant active-job quota reached ({self.settings.max_active_jobs_per_tenant})."
            )

        job_id = str(uuid.uuid4())
        safe_tenant = re.sub(r"[^A-Za-z0-9._-]+", "-", tenant_id).strip(".-") or "default"
        object_prefix = f"tenants/{safe_tenant}/jobs/{job_id}"
        source_object_key = f"{object_prefix}/input.pdf"
        upload_dir = self.settings.root / ".platform" / "uploads" / job_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        source = upload_dir / f"{job_id}.pdf"
        temporary = source.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(source)
        try:
            with pymupdf.open(source) as document:
                if len(document) < 1:
                    raise ValueError("The PDF contains no pages.")
        except Exception:
            source.unlink(missing_ok=True)
            raise ValueError("The uploaded PDF is corrupt or unreadable.")
        self.storage.put_bytes(source_object_key, content, "application/pdf")
        job = TranslationJob(
            id=job_id,
            original_name=safe_filename(filename),
            source_path=str(source),
            source_sha256=source_sha256,
            source_language=normalized_source,
            target_language=normalized_target,
            max_pages=max_pages,
            selected_pages=normalized_pages,
            idempotency_key=normalized_key,
            request_fingerprint=request_fingerprint,
            tenant_id=tenant_id,
            created_by=created_by,
            source_object_key=source_object_key,
            status="queued",
        )
        try:
            with self.database.session() as session:
                session.add(job)
                self.database.add_event(
                    session, job.id, "job_created", original_name=job.original_name,
                    source_sha256=job.source_sha256,
                )
        except IntegrityError:
            source.unlink(missing_ok=True)
            self.storage.delete(source_object_key)
            if not normalized_key:
                raise
            with self.database.session() as session:
                existing = session.scalar(select(TranslationJob).where(
                    TranslationJob.tenant_id == tenant_id,
                    TranslationJob.idempotency_key == normalized_key
                ))
                if existing is None or existing.request_fingerprint != request_fingerprint:
                    raise ValueError("Conflicting idempotent job submission.")
                return existing
        self.queue.notify(job.id)
        return job

    def retry_job(self, job_id: str) -> TranslationJob:
        with self.database.session() as session:
            job = session.get(TranslationJob, job_id)
            if job is None:
                raise KeyError(job_id)
            if job.status not in {"failed", "review_required"}:
                raise ValueError(f"Only failed/review_required jobs can be retried, got {job.status}.")
            job.error_type = None
            job.error_message = None
            job.cancel_requested = False
            job.progress_stage = "queued"
            job.progress_current = 0
            job.progress_total = 0
            self.database.transition(session, job, "queued")
        self.queue.notify(job_id)
        return job

    def list_jobs(self, limit: int = 50, tenant_id: str | None = None) -> list[TranslationJob]:
        with self.database.session() as session:
            statement = select(TranslationJob)
            if tenant_id is not None:
                statement = statement.where(TranslationJob.tenant_id == tenant_id)
            return list(session.scalars(statement.order_by(
                TranslationJob.created_at.desc()
            ).limit(min(max(limit, 1), 200))))

    def cancel_job(self, job_id: str) -> TranslationJob:
        return self.database.request_cancel(job_id)

    def run_claimed_job(
        self,
        job: TranslationJob,
        *,
        llm: Any | None = None,
        runtime: HarnessRuntime | None = None,
    ) -> TranslationJob:
        source = Path(job.source_path)
        effective_source = source
        try:
            if not source.is_file() and job.source_object_key:
                self.storage.download_file(job.source_object_key, source)
            if self.database.is_cancel_requested(job.id):
                raise JobCancelled("Cancellation was requested before translation started.")
            if job.selected_pages:
                effective_source = selected_pages_pdf(
                    self.settings.root, source, job.selected_pages, job.id
                )
            base_settings = Settings.load(require_key=llm is None)
            translation_settings = replace(
                base_settings,
                source_language=getattr(job, "source_language", "Auto") or "Auto",
                target_language=job.target_language,
                api_key="" if llm is not None else base_settings.api_key,
                model="offline-demo" if llm is not None else base_settings.model,
            )
            lock = self.settings.root / ".work" / effective_source.stem / "run.lock"
            worker_id = job.worker_id or "unknown-worker"

            def progress(stage: str, current: int, total: int) -> None:
                if self.database.is_cancel_requested(job.id):
                    raise JobCancelled(f"Cancellation observed during {stage}.")
                self.database.update_progress(job.id, worker_id, stage, current, total)

            with DocumentRunLock(lock):
                book = TranslationPipeline(
                    translation_settings, self.settings.root, llm=llm, runtime=runtime,
                    progress_callback=progress,
                ).run(effective_source, max_pages=job.max_pages)
            output_dir = self.settings.root / "outputs"
            release_path = output_dir / f"{effective_source.stem}.release-report.json"
            release = json.loads(release_path.read_text(encoding="utf-8"))
            object_prefix = f"tenants/{safe_filename(job.tenant_id)}/jobs/{job.id}"
            pdf_object_key = f"{object_prefix}/output.pdf"
            markdown_object_key = f"{object_prefix}/output.md"
            report_object_key = f"{object_prefix}/release-report.json"
            outputs = release.get("outputs", {})
            self.storage.upload_file(pdf_object_key, Path(outputs["pdf"]), "application/pdf")
            self.storage.upload_file(
                markdown_object_key, Path(outputs["markdown"]), "text/markdown; charset=utf-8"
            )
            self.storage.upload_file(report_object_key, release_path, "application/json")
            with self.database.session() as session:
                current = session.get(TranslationJob, job.id)
                if current is None:
                    raise RuntimeError(f"Job disappeared while running: {job.id}")
                current.output_pdf = outputs.get("pdf")
                current.output_markdown = outputs.get("markdown")
                current.release_report = str(release_path)
                current.output_pdf_object_key = pdf_object_key
                current.output_markdown_object_key = markdown_object_key
                current.release_report_object_key = report_object_key
                current.final_ready = bool(release.get("final_ready"))
                status = "succeeded" if current.final_ready else "review_required"
                current.progress_stage = "completed" if current.final_ready else "review_required"
                current.rag_status = "indexing" if current.final_ready else "not_eligible"
                self.database.transition(
                    session, current, status,
                    violation_count=int(release.get("violation_count", 0)),
                )
            if release.get("final_ready"):
                try:
                    page_map = (
                        {index: page for index, page in enumerate(job.selected_pages, start=1)}
                        if job.selected_pages else None
                    )
                    count = RagService(
                        self.database,
                        self.settings.rag_embedding_dim,
                        provider=build_embedding_provider(self.settings),
                    ).index_job(job.id, book, page_map=page_map, tenant_id=job.tenant_id)
                    with self.database.session() as session:
                        current = session.get(TranslationJob, job.id)
                        if current is not None:
                            current.rag_status = "indexed"
                            current.rag_error = None
                        self.database.add_event(session, job.id, "rag_indexed", chunks=count)
                except Exception as index_error:
                    # Translation release and search indexing are separate contracts.
                    # A transient indexing problem must remain visible but cannot rewrite
                    # a truthful successful translation into a failed translation.
                    with self.database.session() as session:
                        current = session.get(TranslationJob, job.id)
                        if current is not None:
                            current.rag_status = "failed"
                            current.rag_error = str(index_error)[:2000]
                        self.database.add_event(
                            session, job.id, "rag_index_failed",
                            error_type=type(index_error).__name__,
                            error=str(index_error)[:1000],
                        )
            return self.database.get_job(job.id)  # type: ignore[return-value]
        except JobCancelled as error:
            with self.database.session() as session:
                current = session.get(TranslationJob, job.id)
                if current is not None and current.status == "running":
                    current.error_type = None
                    current.error_message = None
                    current.progress_stage = "cancelled"
                    self.database.transition(session, current, "cancelled", reason=str(error))
            return self.database.get_job(job.id)  # type: ignore[return-value]
        except Exception as error:
            with self.database.session() as session:
                current = session.get(TranslationJob, job.id)
                if current is not None and current.status == "running":
                    current.error_type = type(error).__name__
                    current.error_message = str(error)[:2000]
                    current.progress_stage = "failed"
                    self.database.transition(session, current, "failed")
            return self.database.get_job(job.id)  # type: ignore[return-value]
