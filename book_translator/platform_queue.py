from __future__ import annotations

import time

from redis import Redis
from redis.exceptions import RedisError

from .platform_config import PlatformSettings


QUEUE_NAME = "document-ai:translation-jobs"


class JobQueue:
    """Redis wake-up queue with the SQL database remaining durable source of truth."""

    def __init__(self, settings: PlatformSettings):
        self._redis = Redis.from_url(settings.redis_url, decode_responses=True) if settings.redis_url else None

    @property
    def backend(self) -> str:
        return "redis" if self._redis is not None else "database-polling"

    def ping(self) -> bool:
        if self._redis is None:
            return True
        try:
            return bool(self._redis.ping())
        except RedisError:
            return False

    def notify(self, job_id: str) -> None:
        if self._redis is None:
            return
        try:
            self._redis.rpush(QUEUE_NAME, job_id)
        except RedisError:
            # The job is already durable in SQL. A worker's polling fallback will
            # discover it even if Redis is temporarily unavailable.
            return

    def wait(self, timeout_seconds: int = 5) -> str | None:
        if self._redis is None:
            time.sleep(min(max(timeout_seconds, 0), 5))
            return None
        try:
            item = self._redis.blpop(QUEUE_NAME, timeout=max(timeout_seconds, 1))
            return item[1] if item else None
        except RedisError:
            time.sleep(1)
            return None
