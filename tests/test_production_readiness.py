from __future__ import annotations

import base64
from dataclasses import replace
import importlib.util
import os
from pathlib import Path

import pytest

from book_translator.api import create_app
from book_translator.platform_config import PlatformSettings
from book_translator.production_readiness import (
    enforce_production_readiness,
    evaluate_production_readiness,
)


def settings(tmp_path: Path, **overrides: object) -> PlatformSettings:
    baseline = PlatformSettings(
        root=tmp_path,
        database_url=f"sqlite:///{(tmp_path / 'platform.db').as_posix()}",
        redis_url=None,
        api_key="development-key",
        max_upload_bytes=1_000_000,
        rag_embedding_dim=256,
        rag_default_top_k=5,
    )
    return replace(baseline, **overrides)


def test_development_configuration_is_not_subject_to_production_contract(tmp_path: Path):
    report = evaluate_production_readiness(settings(tmp_path))

    assert report.ready is True
    assert report.enforced is False
    assert report.blockers == ()


def test_insecure_production_configuration_fails_closed(tmp_path: Path):
    production = settings(tmp_path, deployment_environment="production")

    report = evaluate_production_readiness(production)
    codes = {item.code for item in report.blockers}

    assert report.ready is False
    assert {
        "database_not_postgresql",
        "redis_missing",
        "storage_not_s3",
        "auth_not_oidc",
        "malware_scan_not_fail_closed",
        "artifact_encryption_missing",
        "telemetry_export_missing",
    } <= codes
    with pytest.raises(RuntimeError, match="Production readiness contract failed"):
        enforce_production_readiness(production)
    with pytest.raises(RuntimeError, match="Production readiness contract failed"):
        create_app(production)


def test_complete_production_configuration_passes_without_exposing_secrets(tmp_path: Path):
    encoded_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    production = settings(
        tmp_path,
        deployment_environment="production",
        database_url="postgresql+psycopg://service:opaque@postgres.internal/document_ai",
        redis_url="rediss://redis.internal:6379/0",
        api_key=None,
        storage_backend="s3",
        s3_endpoint_url="https://objects.internal",
        s3_public_endpoint_url="https://downloads.example.com",
        s3_access_key="workload-identity",
        s3_secret_key="opaque-managed-secret",
        auth_mode="oidc",
        oidc_issuer="https://identity.example.com/realms/document-ai",
        oidc_audience="document-ai-api",
        clamav_host="clamav.internal",
        malware_scan_fail_closed=True,
        artifact_encryption_key=encoded_key,
        artifact_encryption_key_id="2026-q3",
        otel_endpoint="https://otel.internal:4317",
    )

    report = enforce_production_readiness(production)
    serialized = report.as_dict()

    assert report.ready is True
    assert report.enforced is True
    assert serialized["blocker_count"] == 0
    assert encoded_key not in str(serialized)
    assert production.s3_secret_key not in str(serialized)


def test_decryption_key_environment_requires_a_string_map(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("ARTIFACT_DECRYPTION_KEYS_JSON", '["not", "a", "map"]')
    with pytest.raises(ValueError, match="must map key IDs"):
        PlatformSettings._decryption_keys_from_environment()

    monkeypatch.setenv("ARTIFACT_DECRYPTION_KEYS_JSON", '{"2026-q2":"encoded"}')
    assert PlatformSettings._decryption_keys_from_environment() == {"2026-q2": "encoded"}


def test_load_gate_report_tracks_tail_latency_and_error_budget():
    script = Path(__file__).resolve().parents[1] / "scripts" / "load-smoke.py"
    spec = importlib.util.spec_from_file_location("load_smoke", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    report = module.calculate_report(
        [(200, 0.010), (200, 0.020), (200, 0.030), (503, 0.100)],
        concurrency=2,
        elapsed_seconds=0.2,
        p95_threshold_ms=150,
        p99_threshold_ms=150,
        minimum_availability_percent=75,
        mode="test",
    )

    assert report["availability_percent"] == 75
    assert report["error_budget_consumed_percent"] == 25
    assert report["p99_ms"] == 100
    assert report["throughput_rps"] == 20
    assert report["status_counts"] == {"200": 3, "503": 1}
    assert report["passed"] is True
