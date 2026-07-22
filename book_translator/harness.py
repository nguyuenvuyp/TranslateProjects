from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TypeVar


T = TypeVar("T")


class BudgetExceeded(RuntimeError):
    """Raised before a model call would exceed a configured hard budget."""


class CircuitOpenError(RuntimeError):
    """Raised without a provider call while repeated transient failures cool down."""


@dataclass(frozen=True)
class HarnessPolicy:
    max_model_calls: int = 1000
    max_input_chars: int = 5_000_000
    max_retries: int = 2
    retry_base_seconds: float = 0.5
    circuit_failure_threshold: int = 3
    circuit_cooldown_seconds: float = 60.0


class JsonlTracer:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **data: object) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **data,
        }
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def is_transient_error(error: Exception) -> bool:
    text = f"{type(error).__name__}: {error}".lower()
    markers = (
        "timeout", "temporar", "429", "rate limit", "500", "502", "503", "504",
        "connection", "empty response", "eof while parsing", "unterminated string",
        "runaway output", "validation error", "json_invalid", "control character",
    )
    return any(marker in text for marker in markers)


class HarnessRuntime:
    """Reliability, budgets and observability around every agent invocation."""

    def __init__(self, tracer: JsonlTracer, policy: HarnessPolicy, run_id: str | None = None):
        self.tracer = tracer
        self.policy = policy
        self.run_id = run_id or uuid.uuid4().hex
        self.model_calls = 0
        self.input_chars = 0
        self.retries = 0
        self.failed_calls = 0
        self.consecutive_transient_failures = 0
        self._circuit_opened_at: float | None = None
        self._circuit_half_open = False

    def _check_circuit(self, agent: str, segment_id: str | None) -> None:
        if self._circuit_opened_at is None:
            return
        elapsed = time.monotonic() - self._circuit_opened_at
        if elapsed < self.policy.circuit_cooldown_seconds:
            self.tracer.emit(
                "circuit_rejected", run_id=self.run_id, agent=agent,
                segment_id=segment_id,
                retry_after_seconds=round(self.policy.circuit_cooldown_seconds - elapsed, 2),
            )
            raise CircuitOpenError(
                f"Provider circuit is open; retry after "
                f"{max(0.0, self.policy.circuit_cooldown_seconds - elapsed):.1f}s."
            )
        self._circuit_half_open = True
        self.tracer.emit("circuit_half_open", run_id=self.run_id, agent=agent,
                         segment_id=segment_id)

    def _record_provider_success(self, agent: str) -> None:
        if self._circuit_opened_at is not None or self._circuit_half_open:
            self.tracer.emit("circuit_closed", run_id=self.run_id, agent=agent)
        self.consecutive_transient_failures = 0
        self._circuit_opened_at = None
        self._circuit_half_open = False

    def _record_terminal_failure(self, agent: str, transient: bool) -> None:
        if not transient:
            return
        self.consecutive_transient_failures += 1
        threshold = self.policy.circuit_failure_threshold
        if threshold > 0 and self.consecutive_transient_failures >= threshold:
            self._circuit_opened_at = time.monotonic()
            self._circuit_half_open = False
            self.tracer.emit(
                "circuit_opened", run_id=self.run_id, agent=agent,
                consecutive_failures=self.consecutive_transient_failures,
                cooldown_seconds=self.policy.circuit_cooldown_seconds,
            )

    def _reserve(self, input_chars: int) -> None:
        if self.model_calls + 1 > self.policy.max_model_calls:
            raise BudgetExceeded(f"Model call budget exceeded ({self.policy.max_model_calls}).")
        if self.input_chars + input_chars > self.policy.max_input_chars:
            raise BudgetExceeded(f"Input character budget exceeded ({self.policy.max_input_chars}).")
        self.model_calls += 1
        self.input_chars += input_chars

    def invoke(
        self,
        *,
        agent: str,
        prompt_version: str,
        prompt_hash: str | None = None,
        operation: Callable[[], T],
        input_chars: int = 0,
        segment_id: str | None = None,
        max_retries: int | None = None,
    ) -> T:
        self._check_circuit(agent, segment_id)
        self._reserve(input_chars)
        call_id = uuid.uuid4().hex
        started = time.perf_counter()
        self.tracer.emit("agent_call_started", run_id=self.run_id, call_id=call_id,
                         agent=agent, prompt_version=prompt_version,
                         prompt_hash=prompt_hash,
                         segment_id=segment_id, input_chars=input_chars)
        retry_limit = self.policy.max_retries if max_retries is None else max(0, max_retries)
        for attempt in range(retry_limit + 1):
            if attempt > 0:
                self._reserve(input_chars)
            try:
                result = operation()
                output_chars = len(result.model_dump_json()) if hasattr(result, "model_dump_json") else len(str(result))
                self.tracer.emit("agent_call_succeeded", run_id=self.run_id, call_id=call_id,
                                 agent=agent, prompt_version=prompt_version,
                                 prompt_hash=prompt_hash,
                                 segment_id=segment_id, attempt=attempt + 1,
                                 latency_ms=round((time.perf_counter() - started) * 1000, 2),
                                 output_chars=output_chars)
                self._record_provider_success(agent)
                return result
            except Exception as error:
                transient = is_transient_error(error)
                if not transient or attempt >= retry_limit:
                    self.failed_calls += 1
                    self._record_terminal_failure(agent, transient)
                    self.tracer.emit("agent_call_failed", run_id=self.run_id, call_id=call_id,
                                     agent=agent, prompt_version=prompt_version,
                                     prompt_hash=prompt_hash,
                                     segment_id=segment_id, attempt=attempt + 1,
                                     transient=transient, error_type=type(error).__name__,
                                     error=str(error))
                    raise
                self.retries += 1
                delay = self.policy.retry_base_seconds * (2 ** attempt)
                print(f"  Retry {agent} {segment_id or ''} after {type(error).__name__} "
                      f"({attempt + 1}/{retry_limit})...", flush=True)
                self.tracer.emit("agent_call_retry", run_id=self.run_id, call_id=call_id,
                                 agent=agent, prompt_version=prompt_version,
                                 prompt_hash=prompt_hash,
                                 segment_id=segment_id, attempt=attempt + 1,
                                 delay_seconds=delay, error_type=type(error).__name__)
                if delay:
                    time.sleep(delay)
        raise AssertionError("unreachable")

    def summary(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "model_calls": self.model_calls,
            "input_chars": self.input_chars,
            "retries": self.retries,
            "failed_calls": self.failed_calls,
            "consecutive_transient_failures": self.consecutive_transient_failures,
            "circuit_open": self._circuit_opened_at is not None,
        }
