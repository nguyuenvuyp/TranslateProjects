from __future__ import annotations

from io import BytesIO
from pathlib import Path
from datetime import timedelta
import asyncio
import base64
import os

import pymupdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from book_translator.api import create_app
from book_translator.models import BookJob, Segment
from book_translator.platform_config import PlatformSettings
from book_translator.platform_db import DocumentChunk, PlatformDatabase, TranslationJob, utc_now
from book_translator.platform_queue import JobQueue
from book_translator.platform_service import PlatformService
from book_translator.rag import RagService
from book_translator.mcp_server import create_mcp_server
from book_translator.auth import Authenticator
from book_translator.chat import ChatService
from book_translator.storage import (
    EncryptedObjectStorage,
    LocalObjectStorage,
    build_object_storage,
)


def pdf_bytes() -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Harness engineering keeps evidence.")
    payload = document.tobytes()
    document.close()
    return payload


@pytest.fixture
def platform_settings(tmp_path: Path) -> PlatformSettings:
    return PlatformSettings(
        root=tmp_path,
        database_url=f"sqlite:///{(tmp_path / 'platform.db').as_posix()}",
        redis_url=None,
        api_key="test-secret",
        max_upload_bytes=1_000_000,
        rag_embedding_dim=256,
        rag_default_top_k=5,
    )


def test_api_creates_durable_authenticated_job(platform_settings: PlatformSettings):
    app = create_app(platform_settings)
    with TestClient(app) as client:
        payload = pdf_bytes()
        assert client.get("/health/live").status_code == 200
        readiness = client.get("/health/ready")
        assert readiness.status_code == 200
        assert readiness.json()["storage_ready"] is True
        assert readiness.json()["malware_scanner_ready"] is True
        assert client.post(
            "/v1/jobs", files={"file": ("book.pdf", payload, "application/pdf")}
        ).status_code == 401
        response = client.post(
            "/v1/jobs",
            headers={"X-API-Key": "test-secret", "Idempotency-Key": "api-request-1"},
            files={"file": ("book.pdf", payload, "application/pdf")},
            data={"pages": "1", "target_language": "Vietnamese"},
        )
        assert response.status_code == 202, response.text
        created = response.json()
        assert created["status"] == "queued"
        assert created["selected_pages"] == [1]
        assert created["progress_stage"] == "queued"
        replay = client.post(
            "/v1/jobs",
            headers={"X-API-Key": "test-secret", "Idempotency-Key": "api-request-1"},
            files={"file": ("book-copy.pdf", payload, "application/pdf")},
            data={"pages": "1", "target_language": "Vietnamese"},
        )
        assert replay.status_code == 202
        assert replay.json()["id"] == created["id"]
        status = client.get(
            f"/v1/jobs/{created['id']}", headers={"X-API-Key": "test-secret"}
        )
        assert status.status_code == 200
        events = client.get(
            f"/v1/jobs/{created['id']}/events", headers={"X-API-Key": "test-secret"}
        ).json()
        assert [item["event"] for item in events] == ["job_created", "idempotency_replayed"]
        cancelled = client.post(
            f"/v1/jobs/{created['id']}/cancel", headers={"X-API-Key": "test-secret"}
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert client.get("/metrics").status_code == 200


def test_api_enforces_tenant_isolation_and_local_object_storage(platform_settings: PlatformSettings):
    app = create_app(platform_settings)
    payload = pdf_bytes()
    tenant_a = {"X-API-Key": "test-secret", "X-Tenant-ID": "tenant-a"}
    tenant_b = {"X-API-Key": "test-secret", "X-Tenant-ID": "tenant-b"}
    with TestClient(app) as client:
        created = client.post(
            "/v1/jobs", headers=tenant_a,
            files={"file": ("book.pdf", payload, "application/pdf")},
        ).json()
        assert created["tenant_id"] == "tenant-a"
        assert client.get("/v1/jobs", headers=tenant_b).json() == []
        assert client.get(f"/v1/jobs/{created['id']}", headers=tenant_b).status_code == 404
        job = app.state.database.get_job(created["id"])
        assert job is not None and job.source_object_key
        assert app.state.service.storage.exists(job.source_object_key)
        summary = client.get("/v1/analytics/summary", headers=tenant_a).json()
        assert summary["jobs_total"] == 1


def test_database_claim_and_transition_contract(platform_settings: PlatformSettings):
    database = PlatformDatabase(platform_settings)
    database.initialize()
    service = PlatformService(platform_settings, database, JobQueue(platform_settings))
    queued = service.create_job(filename="book.pdf", content=pdf_bytes())
    claimed = database.claim_job(queued.id)
    assert claimed is not None
    assert claimed.status == "running"
    assert claimed.attempt_count == 1
    with database.session() as session:
        current = session.get(TranslationJob, queued.id)
        assert current is not None
        with pytest.raises(ValueError, match="Invalid job transition"):
            database.transition(session, current, "queued")


def test_idempotent_submission_reuses_only_the_same_request(platform_settings: PlatformSettings):
    database = PlatformDatabase(platform_settings)
    database.initialize()
    service = PlatformService(platform_settings, database, JobQueue(platform_settings))
    payload = pdf_bytes()
    first = service.create_job(
        filename="book.pdf", content=payload, selected_pages=[1],
        idempotency_key="request-123",
    )
    replay = service.create_job(
        filename="renamed.pdf", content=payload, selected_pages=[1],
        idempotency_key="request-123",
    )
    assert replay.id == first.id
    with pytest.raises(ValueError, match="different request"):
        service.create_job(
            filename="book.pdf", content=payload, target_language="French",
            selected_pages=[1], idempotency_key="request-123",
        )


def test_worker_lease_progress_recovery_and_queued_cancel(platform_settings: PlatformSettings):
    database = PlatformDatabase(platform_settings)
    database.initialize()
    service = PlatformService(platform_settings, database, JobQueue(platform_settings))
    queued = service.create_job(filename="book.pdf", content=pdf_bytes())
    claimed = database.claim_job(queued.id, worker_id="worker-a", lease_seconds=30)
    assert claimed is not None and claimed.worker_id == "worker-a"
    assert database.heartbeat(claimed.id, "worker-a", 30)
    assert database.update_progress(claimed.id, "worker-a", "translating", 2, 10)
    with database.session() as session:
        current = session.get(TranslationJob, claimed.id)
        assert current is not None
        current.lease_expires_at = utc_now() - timedelta(seconds=1)
    assert database.recover_stale_jobs() == [claimed.id]
    recovered = database.get_job(claimed.id)
    assert recovered is not None and recovered.status == "queued"
    cancelled = service.cancel_job(claimed.id)
    assert cancelled.status == "cancelled"
    assert cancelled.cancel_requested


def test_rag_indexes_only_translated_prose_with_original_page_citation(
    platform_settings: PlatformSettings,
):
    database = PlatformDatabase(platform_settings)
    database.initialize()
    with database.session() as session:
        session.add(TranslationJob(
            id="job-1", original_name="book.pdf", source_path="book.pdf",
            source_sha256="0" * 64, target_language="Vietnamese", status="succeeded",
            final_ready=True,
        ))
    book = BookJob(
        source_path="book.pdf", source_language="English", target_language="Vietnamese",
        total_pages=1, extracted_pages=1,
        segments=[
            Segment(id="p0001-b0001", page_number=1, source_text="Harness stores evidence.",
                    translated_text="Harness lưu bằng chứng.", qa_status="pass"),
            Segment(id="p0001-m0001", page_number=1, source_text="x = y + 1", is_math=True),
        ],
    )
    rag = RagService(database)
    assert rag.index_job("job-1", book, page_map={1: 29}) == 1
    results = rag.retrieve("bằng chứng", job_id="job-1", top_k=3)
    assert len(results) == 1
    assert results[0].page_number == 29
    assert results[0].citation == "job-1:p29:p0001-b0001"
    with database.session() as session:
        chunk = session.query(DocumentChunk).one()
        assert chunk.embedding_provider == "local"
        assert chunk.embedding_model == "feature-hash-v1"


def test_chat_session_persists_history_and_citations(platform_settings: PlatformSettings):
    database = PlatformDatabase(platform_settings)
    database.initialize()
    with database.session() as session:
        session.add(TranslationJob(
            id="chat-job", original_name="book.pdf", source_path="book.pdf",
            source_sha256="1" * 64, target_language="Vietnamese", status="succeeded",
            final_ready=True, tenant_id="tenant-a", created_by="user-a",
        ))
    book = BookJob(
        source_path="book.pdf", source_language="English", target_language="Vietnamese",
        total_pages=1, extracted_pages=1,
        segments=[Segment(
            id="segment-a", page_number=1, source_text="Redis wakes the worker.",
            translated_text="Redis đánh thức worker.", qa_status="pass",
        )],
    )
    rag = RagService(database)
    rag.index_job("chat-job", book, tenant_id="tenant-a")
    chats = ChatService(database, rag)
    chat = chats.create_session(
        tenant_id="tenant-a", created_by="user-a", job_id="chat-job", title="Redis"
    )
    _, assistant, passages = chats.send_message(
        session_id=chat.id, tenant_id="tenant-a",
        question="Redis đánh thức gì?", generate_answer=False,
    )
    assert "worker" in assistant.content
    assert assistant.citations == ["chat-job:p1:segment-a"]
    _, history = chats.get_session(chat.id, "tenant-a")
    assert [message.role for message in history] == ["user", "assistant"]
    assert passages[0]["segment_id"] == "segment-a"


def test_mcp_factory_exposes_bounded_platform_tools(platform_settings: PlatformSettings):
    server = create_mcp_server(platform_settings)
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {
        "submit_translation", "translation_status", "retry_translation",
        "cancel_translation", "search_document",
    }


def test_alembic_adopts_pre_migration_sqlite_schema(platform_settings: PlatformSettings):
    database = PlatformDatabase(platform_settings)
    with database.engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE translation_jobs (
                id VARCHAR(36) PRIMARY KEY,
                original_name VARCHAR(255) NOT NULL,
                source_path TEXT NOT NULL,
                source_sha256 VARCHAR(64) NOT NULL,
                target_language VARCHAR(80) NOT NULL,
                max_pages INTEGER,
                selected_pages JSON,
                status VARCHAR(32) NOT NULL,
                attempt_count INTEGER NOT NULL,
                error_type VARCHAR(120),
                error_message TEXT,
                output_pdf TEXT,
                output_markdown TEXT,
                release_report TEXT,
                final_ready BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                started_at DATETIME,
                finished_at DATETIME
            )
        """))
    database.initialize()
    database.initialize()
    columns = {item["name"] for item in inspect(database.engine).get_columns("translation_jobs")}
    assert {"idempotency_key", "progress_stage", "lease_expires_at", "rag_status",
            "tenant_id", "source_object_key"} <= columns


def test_oidc_authenticator_extracts_tenant_and_roles(platform_settings: PlatformSettings):
    oidc_settings = PlatformSettings(
        **{**platform_settings.__dict__, "auth_mode": "oidc",
           "oidc_issuer": "https://issuer.example/realms/document-ai",
           "oidc_audience": "document-ai-api"}
    )
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode({
        "sub": "user-1", "iss": oidc_settings.oidc_issuer,
        "aud": oidc_settings.oidc_audience, "tenant_id": "tenant-a",
        "realm_access": {"roles": ["viewer", "operator"]},
    }, private_key, algorithm="RS256", headers={"kid": "test"})

    class SigningKey:
        key = private_key.public_key()

    class FakeJwks:
        def get_signing_key_from_jwt(self, _: str):
            return SigningKey()

    authenticator = Authenticator(oidc_settings)
    authenticator._jwks = FakeJwks()
    principal = authenticator.authenticate(
        authorization=f"Bearer {token}", api_key=None, tenant_id=None, user_id=None
    )
    assert principal.subject == "user-1"
    assert principal.tenant_id == "tenant-a"
    assert principal.roles == {"viewer", "operator"}


def test_api_rate_limit_and_active_job_quota(platform_settings: PlatformSettings):
    rate_settings = PlatformSettings(
        **{**platform_settings.__dict__, "requests_per_minute": 1}
    )
    with TestClient(create_app(rate_settings)) as client:
        headers = {"X-API-Key": "test-secret", "X-User-ID": "rate-user"}
        assert client.get("/v1/jobs", headers=headers).status_code == 200
        assert client.get("/v1/jobs", headers=headers).status_code == 429

    quota_settings = PlatformSettings(
        **{**platform_settings.__dict__, "requests_per_minute": 120,
           "max_active_jobs_per_tenant": 1}
    )
    with TestClient(create_app(quota_settings)) as client:
        headers = {"X-API-Key": "test-secret", "X-Tenant-ID": "quota-tenant"}
        payload = pdf_bytes()
        first = client.post(
            "/v1/jobs", headers={**headers, "Idempotency-Key": "same"},
            files={"file": ("one.pdf", payload, "application/pdf")},
        )
        assert first.status_code == 202
        replay = client.post(
            "/v1/jobs", headers={**headers, "Idempotency-Key": "same"},
            files={"file": ("one-copy.pdf", payload, "application/pdf")},
        )
        assert replay.status_code == 202
        second = client.post(
            "/v1/jobs", headers=headers,
            files={"file": ("two.pdf", pdf_bytes(), "application/pdf")},
        )
        assert second.status_code == 422
        assert "quota" in second.text.lower()


def test_malware_signature_is_rejected_before_storage(platform_settings: PlatformSettings):
    app = create_app(platform_settings)
    with TestClient(app) as client:
        response = client.post(
            "/v1/jobs", headers={"X-API-Key": "test-secret"},
            files={
                "file": (
                    "unsafe.pdf",
                    b"%PDF-1.7\nEICAR-STANDARD-ANTIVIRUS-TEST-FILE",
                    "application/pdf",
                )
            },
        )
    assert response.status_code == 422
    assert "malware" in response.text.lower()


def test_client_side_encrypted_object_storage_round_trip(platform_settings: PlatformSettings):
    encoded_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    encrypted_settings = PlatformSettings(
        **{**platform_settings.__dict__, "artifact_encryption_key": encoded_key}
    )
    storage = build_object_storage(encrypted_settings)
    object_key = "tenants/a/jobs/1/secret.txt"
    plaintext = b"translation artifact"
    storage.put_bytes(object_key, plaintext, "text/plain")

    raw_path = platform_settings.root / ".platform" / "objects" / object_key
    assert raw_path.read_bytes() != plaintext
    assert plaintext not in raw_path.read_bytes()
    destination = platform_settings.root / "decrypted.txt"
    storage.download_file(object_key, destination)
    assert destination.read_bytes() == plaintext
    assert storage.local_path(object_key) is None
    assert storage.presigned_download(object_key) is None


def test_artifact_encryption_key_rotation_keeps_old_objects_readable(
    platform_settings: PlatformSettings,
):
    old_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    new_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    object_key = "tenants/a/jobs/rotation/artifact.pdf"
    plaintext = b"artifact protected across key rotation"

    old_storage = build_object_storage(
        PlatformSettings(
            **{
                **platform_settings.__dict__,
                "artifact_encryption_key": old_key,
                "artifact_encryption_key_id": "2026-q2",
            }
        )
    )
    old_storage.put_bytes(object_key, plaintext, "application/pdf")

    rotating_storage = build_object_storage(
        PlatformSettings(
            **{
                **platform_settings.__dict__,
                "artifact_encryption_key": new_key,
                "artifact_encryption_key_id": "2026-q3",
                "artifact_decryption_keys": {"2026-q2": old_key},
            }
        )
    )
    recovered = platform_settings.root / "recovered-before-rewrap.pdf"
    rotating_storage.download_file(object_key, recovered)
    assert recovered.read_bytes() == plaintext

    rotating_storage.put_bytes(object_key, plaintext, "application/pdf")
    raw_path = platform_settings.root / ".platform" / "objects" / object_key
    assert b"2026-q3" in raw_path.read_bytes()
    assert plaintext not in raw_path.read_bytes()

    new_only_storage = build_object_storage(
        PlatformSettings(
            **{
                **platform_settings.__dict__,
                "artifact_encryption_key": new_key,
                "artifact_encryption_key_id": "2026-q3",
                "artifact_decryption_keys": {},
            }
        )
    )
    recovered_after_rewrap = platform_settings.root / "recovered-after-rewrap.pdf"
    new_only_storage.download_file(object_key, recovered_after_rewrap)
    assert recovered_after_rewrap.read_bytes() == plaintext


def test_artifact_keyring_reads_legacy_docenc1_objects(platform_settings: PlatformSettings):
    object_key = "tenants/a/jobs/legacy/artifact.bin"
    plaintext = b"legacy encrypted artifact"
    old_key_bytes = os.urandom(32)
    old_key = base64.urlsafe_b64encode(old_key_bytes).decode("ascii").rstrip("=")
    new_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    nonce = os.urandom(12)
    legacy = (
        b"DOCENC1"
        + nonce
        + AESGCM(old_key_bytes).encrypt(nonce, plaintext, object_key.encode("utf-8"))
    )
    inner = LocalObjectStorage(platform_settings.root)
    inner.put_bytes(object_key, legacy, "application/octet-stream")
    storage = EncryptedObjectStorage(
        inner,
        new_key,
        active_key_id="new-version",
        decryption_keys={"legacy": old_key},
    )

    destination = platform_settings.root / "legacy-recovered.bin"
    storage.download_file(object_key, destination)

    assert destination.read_bytes() == plaintext


def test_artifact_envelope_authenticates_key_id(platform_settings: PlatformSettings):
    encoded_key = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    object_key = "tenants/a/jobs/tamper/artifact.bin"
    inner = LocalObjectStorage(platform_settings.root)
    writer = EncryptedObjectStorage(inner, encoded_key, active_key_id="key-a")
    writer.put_bytes(object_key, b"authenticated envelope", "application/octet-stream")
    raw_path = platform_settings.root / ".platform" / "objects" / object_key
    raw_path.write_bytes(raw_path.read_bytes().replace(b"key-a", b"key-b", 1))
    reader = EncryptedObjectStorage(
        inner,
        encoded_key,
        active_key_id="key-b",
        decryption_keys={"key-a": encoded_key},
    )

    with pytest.raises(ValueError, match="authentication failed"):
        reader.download_file(object_key, platform_settings.root / "tampered.bin")
