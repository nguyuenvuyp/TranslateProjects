from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .embeddings import build_embedding_provider
from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase
from .platform_queue import JobQueue
from .platform_service import PlatformService
from .rag import RagService


def create_mcp_server(platform_settings: PlatformSettings | None = None) -> FastMCP:
    settings = platform_settings or PlatformSettings.load()
    database = PlatformDatabase(settings)
    database.initialize()
    queue = JobQueue(settings)
    service = PlatformService(settings, database, queue)
    rag = RagService(
        database, settings.rag_embedding_dim, provider=build_embedding_provider(settings)
    )
    server = FastMCP("document-ai-platform")

    @server.tool()
    def submit_translation(
        source_path: str,
        source_language: str = "Auto",
        target_language: str = "Vietnamese",
        max_pages: int | None = None,
        pages: list[int] | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        """Submit a local PDF to the durable translation queue."""
        path = Path(source_path).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() != ".pdf":
            raise ValueError("source_path must identify an existing PDF")
        job = service.create_job(
            filename=path.name,
            content=path.read_bytes(),
            source_language=source_language,
            target_language=target_language,
            max_pages=max_pages,
            selected_pages=pages,
            idempotency_key=idempotency_key,
            tenant_id=settings.mcp_tenant_id,
            created_by="mcp-client",
        )
        return {"job_id": job.id, "status": job.status, "source_sha256": job.source_sha256}

    @server.tool()
    def translation_status(job_id: str) -> dict:
        """Return durable progress, lease, RAG, and release evidence for one job."""
        job = database.get_job(job_id)
        if job is None or job.tenant_id != settings.mcp_tenant_id:
            raise ValueError("job not found")
        return {
            "job_id": job.id,
            "status": job.status,
            "attempt_count": job.attempt_count,
            "progress": {
                "stage": job.progress_stage,
                "current": job.progress_current,
                "total": job.progress_total,
            },
            "final_ready": job.final_ready,
            "rag_status": job.rag_status,
            "output_pdf": job.output_pdf,
            "release_report": job.release_report,
            "error_type": job.error_type,
            "error_message": job.error_message,
        }

    @server.tool()
    def retry_translation(job_id: str) -> dict:
        """Requeue a failed or review-required translation job."""
        current = database.get_job(job_id)
        if current is None or current.tenant_id != settings.mcp_tenant_id:
            raise ValueError("job not found")
        job = service.retry_job(job_id)
        return {"job_id": job.id, "status": job.status}

    @server.tool()
    def cancel_translation(job_id: str) -> dict:
        """Cancel a queued job or request cooperative cancellation of a running job."""
        current = database.get_job(job_id)
        if current is None or current.tenant_id != settings.mcp_tenant_id:
            raise ValueError("job not found")
        job = service.cancel_job(job_id)
        return {"job_id": job.id, "status": job.status,
                "cancel_requested": job.cancel_requested}

    @server.tool()
    def search_document(question: str, job_id: str | None = None, top_k: int = 5) -> dict:
        """Retrieve final-ready document passages with page-level citations."""
        if job_id:
            job = database.get_job(job_id)
            if (job is None or job.tenant_id != settings.mcp_tenant_id
                    or not job.final_ready):
                raise ValueError("job must exist and be final-ready")
        passages = rag.retrieve(
            question, job_id=job_id, tenant_id=settings.mcp_tenant_id, top_k=top_k
        )
        return {"question": question, "passages": [item.__dict__ for item in passages]}

    return server


mcp = create_mcp_server()


if __name__ == "__main__":
    mcp.run()
