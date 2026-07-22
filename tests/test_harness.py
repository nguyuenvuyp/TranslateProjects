import json

import pytest

from book_translator.harness import BudgetExceeded, CircuitOpenError, HarnessPolicy, HarnessRuntime, JsonlTracer
from book_translator.models import Segment
from book_translator.render import _publishable


def test_runtime_retries_transient_failure_and_traces_it(tmp_path):
    attempts = 0
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_retries=2, retry_base_seconds=0))

    def flaky():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("temporary timeout")
        return "ok"

    assert runtime.invoke(
        agent="test", prompt_version="v1", prompt_hash="a" * 64, operation=flaky
    ) == "ok"
    assert runtime.model_calls == 2
    assert runtime.retries == 1
    events = [json.loads(line)["event"] for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert events == ["agent_call_started", "agent_call_retry", "agent_call_succeeded"]
    records = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert all(record["prompt_hash"] == "a" * 64 for record in records)


def test_runtime_retries_empty_model_response(tmp_path):
    attempts = 0
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_retries=2, retry_base_seconds=0))

    def empty_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("Vision model returned an empty response.")
        return "ok"

    assert runtime.invoke(agent="vision", prompt_version="v1", operation=empty_once) == "ok"
    assert attempts == 2
    assert runtime.retries == 1


def test_runtime_retries_truncated_json_response(tmp_path):
    attempts = 0
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_retries=2, retry_base_seconds=0))

    def truncated_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("Invalid JSON: EOF while parsing a string")
        return "ok"

    assert runtime.invoke(agent="vision", prompt_version="v2", operation=truncated_once) == "ok"
    assert attempts == 2
    assert runtime.retries == 1


def test_runtime_retries_model_contract_validation_error(tmp_path):
    attempts = 0
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_retries=2, retry_base_seconds=0))

    def invalid_json_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("1 validation error: json_invalid control character")
        return "ok"

    assert runtime.invoke(agent="qa", prompt_version="v1", operation=invalid_json_once) == "ok"
    assert attempts == 2
    assert runtime.retries == 1


def test_runtime_can_limit_retries_for_an_expensive_operation(tmp_path):
    attempts = 0
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_retries=5, retry_base_seconds=0))

    def always_empty():
        nonlocal attempts
        attempts += 1
        raise RuntimeError("Vision model returned an empty response.")

    with pytest.raises(RuntimeError):
        runtime.invoke(agent="vision", prompt_version="v2", operation=always_empty,
                       max_retries=1)
    assert attempts == 2


def test_runtime_enforces_call_budget_before_execution(tmp_path):
    runtime = HarnessRuntime(JsonlTracer(tmp_path / "events.jsonl"),
                             HarnessPolicy(max_model_calls=1, retry_base_seconds=0))
    runtime.invoke(agent="test", prompt_version="v1", operation=lambda: "ok")
    with pytest.raises(BudgetExceeded):
        runtime.invoke(agent="test", prompt_version="v1", operation=lambda: "never")


def test_circuit_breaker_rejects_calls_after_repeated_transient_failures(tmp_path):
    runtime = HarnessRuntime(
        JsonlTracer(tmp_path / "events.jsonl"),
        HarnessPolicy(max_retries=0, retry_base_seconds=0,
                      circuit_failure_threshold=2, circuit_cooldown_seconds=999),
    )

    for _ in range(2):
        with pytest.raises(TimeoutError):
            runtime.invoke(agent="vision", prompt_version="v2",
                           operation=lambda: (_ for _ in ()).throw(TimeoutError("timeout")))

    with pytest.raises(CircuitOpenError):
        runtime.invoke(agent="vision", prompt_version="v2", operation=lambda: "not called")
    events = [json.loads(line)["event"] for line in
              (tmp_path / "events.jsonl").read_text().splitlines()]
    assert "circuit_opened" in events
    assert "circuit_rejected" in events


def test_review_gate_holds_pending_and_rejected_segments():
    segment = Segment(id="s1", page_number=1, source_text="a", translated_text="b")
    assert _publishable(segment)
    segment.review_status = "pending"
    assert not _publishable(segment)
    segment.review_status = "approved"
    assert _publishable(segment)
    segment.review_status = "rejected"
    assert not _publishable(segment)
