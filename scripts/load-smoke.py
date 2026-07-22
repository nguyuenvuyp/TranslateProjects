from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import statistics
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx


def request(url: str, timeout_seconds: float) -> tuple[int, float]:
    started = time.perf_counter()
    try:
        response = httpx.get(url, timeout=timeout_seconds)
        return response.status_code, time.perf_counter() - started
    except httpx.HTTPError:
        return 0, time.perf_counter() - started


def percentile(sorted_values: list[float], percentile_value: float) -> float:
    if not sorted_values:
        raise ValueError("At least one latency sample is required.")
    rank = max(1, math.ceil((percentile_value / 100) * len(sorted_values)))
    return sorted_values[min(rank - 1, len(sorted_values) - 1)]


def calculate_report(
    results: list[tuple[int, float]],
    *,
    concurrency: int,
    elapsed_seconds: float,
    p95_threshold_ms: float,
    p99_threshold_ms: float,
    minimum_availability_percent: float,
    mode: str,
) -> dict[str, object]:
    if not results:
        raise ValueError("Load gate produced no samples.")
    latencies = sorted(duration * 1000 for _, duration in results)
    status_counts = Counter(str(status) if status else "transport_error" for status, _ in results)
    successes = sum(200 <= status < 300 for status, _ in results)
    failures = len(results) - successes
    availability = successes / len(results) * 100
    p95 = percentile(latencies, 95)
    p99 = percentile(latencies, 99)
    passed = (
        availability >= minimum_availability_percent
        and p95 <= p95_threshold_ms
        and p99 <= p99_threshold_ms
    )
    return {
        "schema_version": 1,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "requests": len(results),
        "concurrency": concurrency,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "throughput_rps": round(len(results) / max(elapsed_seconds, 0.001), 2),
        "successes": successes,
        "failures": failures,
        "availability_percent": round(availability, 4),
        "required_availability_percent": minimum_availability_percent,
        "error_budget_consumed_percent": round(100 - availability, 4),
        "mean_ms": round(statistics.mean(latencies), 2),
        "p50_ms": round(percentile(latencies, 50), 2),
        "p95_ms": round(p95, 2),
        "p99_ms": round(p99, 2),
        "max_ms": round(max(latencies), 2),
        "p95_threshold_ms": p95_threshold_ms,
        "p99_threshold_ms": p99_threshold_ms,
        "status_counts": dict(sorted(status_counts.items())),
        "passed": passed,
    }


def run_fixed(
    pool: concurrent.futures.ThreadPoolExecutor,
    *,
    url: str,
    request_count: int,
    timeout_seconds: float,
) -> list[tuple[int, float]]:
    return list(pool.map(lambda _: request(url, timeout_seconds), range(request_count)))


def run_for_duration(
    pool: concurrent.futures.ThreadPoolExecutor,
    *,
    url: str,
    duration_seconds: float,
    concurrency: int,
    timeout_seconds: float,
) -> list[tuple[int, float]]:
    deadline = time.perf_counter() + duration_seconds
    results: list[tuple[int, float]] = []
    while time.perf_counter() < deadline:
        futures = [
            pool.submit(request, url, timeout_seconds)
            for _ in range(concurrency)
        ]
        results.extend(future.result() for future in futures)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Repeatable availability, latency, and throughput SLO gate."
    )
    parser.add_argument("--url", default="http://127.0.0.1:8000/health/ready")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=0,
        help="When positive, run a time-bounded soak instead of a fixed request count.",
    )
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--warmup-requests", type=int, default=5)
    parser.add_argument("--timeout-seconds", type=float, default=15)
    parser.add_argument(
        "--p95-ms",
        type=float,
        default=5000,
        help="Local dependency-aware p95 SLO; production must define its own target.",
    )
    parser.add_argument("--p99-ms", type=float, default=10000)
    parser.add_argument("--min-availability-percent", type=float, default=100.0)
    parser.add_argument("--report", type=Path, help="Optional atomic JSON evidence output")
    args = parser.parse_args()

    if args.requests < 1 or args.concurrency < 1 or args.warmup_requests < 0:
        parser.error("requests/concurrency must be positive and warmup-requests cannot be negative")
    if args.duration_seconds < 0 or args.timeout_seconds <= 0:
        parser.error("duration cannot be negative and timeout must be positive")
    if not 0 <= args.min_availability_percent <= 100:
        parser.error("min-availability-percent must be between 0 and 100")

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        if args.warmup_requests:
            run_fixed(
                pool,
                url=args.url,
                request_count=args.warmup_requests,
                timeout_seconds=args.timeout_seconds,
            )
        started = time.perf_counter()
        if args.duration_seconds > 0:
            mode = "duration"
            results = run_for_duration(
                pool,
                url=args.url,
                duration_seconds=args.duration_seconds,
                concurrency=args.concurrency,
                timeout_seconds=args.timeout_seconds,
            )
        else:
            mode = "fixed_requests"
            results = run_fixed(
                pool,
                url=args.url,
                request_count=args.requests,
                timeout_seconds=args.timeout_seconds,
            )
        elapsed = time.perf_counter() - started

    report = calculate_report(
        results,
        concurrency=args.concurrency,
        elapsed_seconds=elapsed,
        p95_threshold_ms=args.p95_ms,
        p99_threshold_ms=args.p99_ms,
        minimum_availability_percent=args.min_availability_percent,
        mode=mode,
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    print(payload, end="")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.report.with_suffix(args.report.suffix + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(args.report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
