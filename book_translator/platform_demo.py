from __future__ import annotations

import json
from pathlib import Path

from .demo import DemoLLMClient, create_demo_pdf
from .harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase
from .platform_queue import JobQueue
from .platform_service import PlatformService
from .rag import RagService
from .embeddings import build_embedding_provider


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    demo_root = root / ".platform" / "offline-demo"
    demo_root.mkdir(parents=True, exist_ok=True)
    database_path = demo_root / "platform.db"
    database_path.unlink(missing_ok=True)
    settings = PlatformSettings(
        root=root,
        database_url=f"sqlite:///{database_path.as_posix()}",
        redis_url=None,
        api_key=None,
        max_upload_bytes=10_000_000,
        rag_embedding_dim=256,
        rag_default_top_k=5,
    )
    database = PlatformDatabase(settings)
    database.initialize()
    queue = JobQueue(settings)
    service = PlatformService(settings, database, queue)
    source = create_demo_pdf(demo_root / "platform-harness-demo.pdf")
    submitted = service.create_job(filename=source.name, content=source.read_bytes())
    claimed = database.claim_job(submitted.id)
    if claimed is None:
        raise RuntimeError("Offline demo job could not be claimed.")
    trace = demo_root / "harness-events.jsonl"
    trace.unlink(missing_ok=True)
    runtime = HarnessRuntime(
        JsonlTracer(trace),
        HarnessPolicy(max_model_calls=30, max_input_chars=200_000,
                      max_retries=2, retry_base_seconds=0.0),
        run_id="platform-offline-demo",
    )
    result = service.run_claimed_job(
        claimed, llm=DemoLLMClient(), runtime=runtime
    )
    passages = RagService(database, provider=build_embedding_provider(settings)).retrieve(
        "harness evidence API URL", job_id=result.id, top_k=3
    ) if result.final_ready else []
    print(json.dumps({
        "job_id": result.id,
        "status": result.status,
        "final_ready": result.final_ready,
        "progress": {"stage": result.progress_stage, "current": result.progress_current,
                     "total": result.progress_total},
        "rag_status": result.rag_status,
        "output_pdf": result.output_pdf,
        "release_report": result.release_report,
        "queue_backend": queue.backend,
        "rag_passages": [item.__dict__ for item in passages],
        "harness_summary": runtime.summary(),
        "trace": str(trace),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
