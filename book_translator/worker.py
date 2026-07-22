from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import threading
import uuid
from contextlib import contextmanager

from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase
from .platform_queue import JobQueue
from .platform_service import PlatformService
from .production_readiness import enforce_production_readiness


@contextmanager
def lease_heartbeat(
    database: PlatformDatabase,
    job_id: str,
    worker_id: str,
    lease_seconds: int,
):
    stopped = threading.Event()
    interval = max(10, lease_seconds // 3)

    def beat() -> None:
        while not stopped.wait(interval):
            if not database.heartbeat(job_id, worker_id, lease_seconds):
                return

    thread = threading.Thread(target=beat, name=f"lease-{job_id}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join(timeout=2)


def run_worker(*, once: bool = False, wait_seconds: int = 5) -> int:
    settings = PlatformSettings.load()
    enforce_production_readiness(settings)
    database = PlatformDatabase(settings)
    database.initialize()
    queue = JobQueue(settings)
    service = PlatformService(settings, database, queue)
    stopped = False

    def stop(*_: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    print(json.dumps({"event": "worker_started", "queue": queue.backend}), flush=True)
    worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    processed = 0
    while not stopped:
        recovered = database.recover_stale_jobs()
        for recovered_id in recovered:
            print(json.dumps({"event": "stale_job_recovered", "job_id": recovered_id}), flush=True)
        notified_id = queue.wait(0 if once else wait_seconds)
        claim_args = {"worker_id": worker_id, "lease_seconds": settings.job_lease_seconds}
        job = (database.claim_job(notified_id, **claim_args) if notified_id
               else database.claim_job(**claim_args))
        if job is None:
            if once:
                break
            continue
        print(json.dumps({"event": "job_started", "job_id": job.id,
                          "attempt": job.attempt_count}), flush=True)
        with lease_heartbeat(database, job.id, worker_id, settings.job_lease_seconds):
            result = service.run_claimed_job(job)
        processed += 1
        print(json.dumps({"event": "job_finished", "job_id": job.id,
                          "status": result.status if result else "missing"}), flush=True)
        if once:
            break
    database.engine.dispose()
    return processed


def main() -> None:
    parser = argparse.ArgumentParser(description="Document AI background worker")
    parser.add_argument("--once", action="store_true", help="Process at most one queued job")
    parser.add_argument("--wait-seconds", type=int, default=None)
    args = parser.parse_args()
    settings = PlatformSettings.load()
    wait_seconds = settings.worker_poll_seconds if args.wait_seconds is None else max(1, args.wait_seconds)
    run_worker(once=args.once, wait_seconds=wait_seconds)


if __name__ == "__main__":
    main()
