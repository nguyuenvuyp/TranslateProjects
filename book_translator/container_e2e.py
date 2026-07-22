from __future__ import annotations

import json
import uuid
from pathlib import Path

from .demo import DemoLLMClient, create_demo_pdf
from .embeddings import build_embedding_provider
from .harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase
from .platform_queue import JobQueue
from .platform_service import PlatformService
from .rag import RagService


def main() -> None:
    """Exercise the real configured database, queue, and object store without model spend."""
    settings = PlatformSettings.load()
    if settings.database_url.startswith("sqlite"):
        raise RuntimeError("Container E2E requires the configured PostgreSQL database.")
    if settings.storage_backend != "s3":
        raise RuntimeError("Container E2E requires the configured S3-compatible object store.")

    run_id = f"container-e2e-{uuid.uuid4().hex[:8]}"
    e2e_root = settings.root / ".platform" / "container-e2e" / run_id
    e2e_root.mkdir(parents=True, exist_ok=True)
    source = create_demo_pdf(e2e_root / "container-e2e.pdf")

    database = PlatformDatabase(settings)
    database.initialize()
    queue = JobQueue(settings)
    service = PlatformService(settings, database, queue)
    submitted = service.create_job(
        filename=source.name,
        content=source.read_bytes(),
        tenant_id="e2e-tenant",
        created_by="container-e2e",
        idempotency_key=run_id,
    )
    claimed = database.claim_job(
        submitted.id, worker_id=run_id, lease_seconds=settings.job_lease_seconds
    )
    if claimed is None:
        raise RuntimeError("Container E2E job could not be claimed.")

    trace = e2e_root / "harness-events.jsonl"
    runtime = HarnessRuntime(
        JsonlTracer(trace),
        HarnessPolicy(
            max_model_calls=30,
            max_input_chars=200_000,
            max_retries=2,
            retry_base_seconds=0.0,
        ),
        run_id=run_id,
    )
    result = service.run_claimed_job(claimed, llm=DemoLLMClient(), runtime=runtime)
    if result.status != "succeeded" or not result.final_ready or result.rag_status != "indexed":
        raise RuntimeError(
            f"Container E2E release failed: {result.status=}, "
            f"{result.final_ready=}, {result.rag_status=}"
        )
    object_keys = {
        "source": result.source_object_key,
        "pdf": result.output_pdf_object_key,
        "markdown": result.output_markdown_object_key,
        "release_report": result.release_report_object_key,
    }
    missing = [name for name, key in object_keys.items() if not key or not service.storage.exists(key)]
    if missing:
        raise RuntimeError(f"Container E2E object storage is missing: {missing}")

    passages = RagService(
        database, provider=build_embedding_provider(settings)
    ).retrieve(
        "harness evidence API URL",
        job_id=result.id,
        tenant_id="e2e-tenant",
        top_k=3,
    )
    if not passages:
        raise RuntimeError("Container E2E RAG retrieval returned no passages.")

    print(json.dumps({
        "run_id": run_id,
        "job_id": result.id,
        "status": result.status,
        "final_ready": result.final_ready,
        "rag_status": result.rag_status,
        "queue_backend": queue.backend,
        "storage_backend": service.storage.backend,
        "objects_verified": sorted(object_keys),
        "citations": [passage.citation for passage in passages],
        "harness_summary": runtime.summary(),
    }, ensure_ascii=False, indent=2))
    database.engine.dispose()


if __name__ == "__main__":
    main()
