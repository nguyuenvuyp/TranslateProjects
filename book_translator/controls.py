from __future__ import annotations

import socket
import threading
import time
from collections import defaultdict

import redis

from .platform_config import PlatformSettings


class RateLimiter:
    """Fixed-window limiter backed by Redis when available, with a local fallback."""

    def __init__(self, settings: PlatformSettings):
        self.limit = settings.requests_per_minute
        self._redis = redis.Redis.from_url(settings.redis_url) if settings.redis_url else None
        self._local: dict[tuple[str, int], int] = defaultdict(int)
        self._lock = threading.Lock()

    def allow(self, identity: str) -> bool:
        window = int(time.time() // 60)
        key = f"document-ai:rate:{identity}:{window}"
        if self._redis is not None:
            try:
                with self._redis.pipeline() as pipe:
                    pipe.incr(key)
                    pipe.expire(key, 120)
                    count, _ = pipe.execute()
                return int(count) <= self.limit
            except redis.RedisError:
                pass
        with self._lock:
            count = self._local[(identity, window)] + 1
            self._local[(identity, window)] = count
            for stale in [item for item in self._local if item[1] < window - 1]:
                self._local.pop(stale, None)
            return count <= self.limit


class MalwareScanner:
    """Rejects known test malware and optionally streams uploads through ClamAV."""

    EICAR_MARKER = b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE"

    def __init__(self, settings: PlatformSettings):
        self.host = settings.clamav_host
        self.port = settings.clamav_port
        self.fail_closed = settings.malware_scan_fail_closed

    def scan(self, content: bytes) -> None:
        if self.EICAR_MARKER in content:
            raise ValueError("Upload rejected by malware scan: EICAR test signature.")
        if not self.host:
            return
        try:
            with socket.create_connection((self.host, self.port), timeout=10) as client:
                client.sendall(b"zINSTREAM\0")
                for offset in range(0, len(content), 64 * 1024):
                    chunk = content[offset:offset + 64 * 1024]
                    client.sendall(len(chunk).to_bytes(4, "big") + chunk)
                client.sendall((0).to_bytes(4, "big"))
                response = client.recv(4096).decode("utf-8", errors="replace")
        except OSError as error:
            if self.fail_closed:
                raise RuntimeError("Malware scanner is unavailable.") from error
            return
        if "FOUND" in response:
            signature = response.split(":", 1)[-1].replace("FOUND", "").strip(" \x00")
            raise ValueError(f"Upload rejected by malware scan: {signature or 'threat found'}.")
        if "OK" not in response and self.fail_closed:
            raise RuntimeError(f"Malware scanner returned an invalid response: {response!r}")

    def ready(self) -> bool:
        if not self.host:
            return not self.fail_closed
        try:
            with socket.create_connection((self.host, self.port), timeout=3) as client:
                client.sendall(b"zPING\0")
                response = client.recv(64).decode("utf-8", errors="replace")
            return "PONG" in response
        except OSError:
            return False
