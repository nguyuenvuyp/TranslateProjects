from __future__ import annotations

from collections import Counter

from sqlalchemy import select

from .platform_db import JobEvent, PlatformDatabase, TranslationJob


def analytics_summary(database: PlatformDatabase, tenant_id: str | None) -> dict[str, object]:
    with database.session() as session:
        statement = select(TranslationJob)
        if tenant_id is not None:
            statement = statement.where(TranslationJob.tenant_id == tenant_id)
        jobs = list(session.scalars(statement))
        job_ids = [job.id for job in jobs]
        events = list(session.scalars(
            select(JobEvent).where(JobEvent.job_id.in_(job_ids))
        )) if job_ids else []
    statuses = Counter(job.status for job in jobs)
    completed = [job for job in jobs if job.started_at and job.finished_at]
    durations = [
        (job.finished_at - job.started_at).total_seconds()
        for job in completed
    ]
    attempts = sum(job.attempt_count for job in jobs)
    return {
        "scope": tenant_id or "all-tenants",
        "jobs_total": len(jobs),
        "status_counts": dict(sorted(statuses.items())),
        "final_ready": sum(job.final_ready for job in jobs),
        "rag_indexed": sum(job.rag_status == "indexed" for job in jobs),
        "average_duration_seconds": (
            round(sum(durations) / len(durations), 3) if durations else None
        ),
        "attempts_total": attempts,
        "retries_estimate": max(0, attempts - len(jobs)),
        "audit_events": len(events),
        "failed_events": sum(event.event in {"rag_index_failed"} for event in events),
    }
