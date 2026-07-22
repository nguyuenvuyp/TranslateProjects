from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class PlatformSettings:
    """Infrastructure settings for the API/worker layer around the harness."""

    root: Path
    database_url: str
    redis_url: str | None
    api_key: str | None
    max_upload_bytes: int
    rag_embedding_dim: int
    rag_default_top_k: int
    rag_embedding_provider: str = "local"
    rag_embedding_model: str = "feature-hash-v1"
    job_lease_seconds: int = 300
    worker_poll_seconds: int = 5
    storage_backend: str = "local"
    s3_endpoint_url: str | None = None
    s3_public_endpoint_url: str | None = None
    s3_access_key: str | None = None
    s3_secret_key: str | None = None
    s3_bucket: str = "document-ai"
    s3_region: str = "us-east-1"
    auth_mode: str = "api_key"
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_tenant_claim: str = "tenant_id"
    oidc_roles_claim: str = "realm_access.roles"
    otel_endpoint: str | None = None
    otel_service_name: str = "document-ai-api"
    mcp_tenant_id: str = "default"
    requests_per_minute: int = 120
    max_active_jobs_per_tenant: int = 20
    clamav_host: str | None = None
    clamav_port: int = 3310
    malware_scan_fail_closed: bool = False
    artifact_encryption_key: str | None = None
    artifact_encryption_key_id: str = "primary"
    artifact_decryption_keys: dict[str, str] = field(default_factory=dict)
    deployment_environment: str = "development"

    @staticmethod
    def _decryption_keys_from_environment() -> dict[str, str]:
        raw = os.getenv("ARTIFACT_DECRYPTION_KEYS_JSON", "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError("ARTIFACT_DECRYPTION_KEYS_JSON must be a JSON object.") from error
        if not isinstance(parsed, dict) or not all(
            isinstance(key_id, str) and isinstance(value, str)
            for key_id, value in parsed.items()
        ):
            raise ValueError("ARTIFACT_DECRYPTION_KEYS_JSON must map key IDs to base64 keys.")
        return {key_id.strip(): value.strip() for key_id, value in parsed.items()}

    @classmethod
    def load(cls) -> "PlatformSettings":
        load_dotenv()
        package_root = Path(__file__).resolve().parent.parent
        configured_root = os.getenv("PLATFORM_ROOT", "").strip()
        root = Path(configured_root).resolve() if configured_root else package_root
        database_url = os.getenv(
            "DATABASE_URL", f"sqlite:///{(root / '.platform' / 'platform.db').as_posix()}"
        ).strip()
        redis_url = os.getenv("REDIS_URL", "").strip() or None
        api_key = os.getenv("PLATFORM_API_KEY", "").strip() or None
        dimension = int(os.getenv("RAG_EMBEDDING_DIM", "256"))
        if dimension != 256:
            raise ValueError("RAG_EMBEDDING_DIM is fixed at 256 for the current database schema.")
        return cls(
            root=root,
            database_url=database_url,
            redis_url=redis_url,
            api_key=api_key,
            max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024))),
            rag_embedding_dim=dimension,
            rag_default_top_k=int(os.getenv("RAG_DEFAULT_TOP_K", "5")),
            rag_embedding_provider=os.getenv("RAG_EMBEDDING_PROVIDER", "local").strip().lower(),
            rag_embedding_model=os.getenv("RAG_EMBEDDING_MODEL", "feature-hash-v1").strip(),
            job_lease_seconds=max(30, int(os.getenv("JOB_LEASE_SECONDS", "300"))),
            worker_poll_seconds=max(1, int(os.getenv("WORKER_POLL_SECONDS", "5"))),
            storage_backend=os.getenv("STORAGE_BACKEND", "local").strip().lower(),
            s3_endpoint_url=os.getenv("S3_ENDPOINT_URL", "").strip() or None,
            s3_public_endpoint_url=os.getenv("S3_PUBLIC_ENDPOINT_URL", "").strip() or None,
            s3_access_key=os.getenv("S3_ACCESS_KEY", "").strip() or None,
            s3_secret_key=os.getenv("S3_SECRET_KEY", "").strip() or None,
            s3_bucket=os.getenv("S3_BUCKET", "document-ai").strip(),
            s3_region=os.getenv("S3_REGION", "us-east-1").strip(),
            auth_mode=os.getenv("AUTH_MODE", "api_key").strip().lower(),
            oidc_issuer=os.getenv("OIDC_ISSUER", "").strip().rstrip("/") or None,
            oidc_audience=os.getenv("OIDC_AUDIENCE", "").strip() or None,
            oidc_jwks_url=os.getenv("OIDC_JWKS_URL", "").strip() or None,
            oidc_tenant_claim=os.getenv("OIDC_TENANT_CLAIM", "tenant_id").strip(),
            oidc_roles_claim=os.getenv("OIDC_ROLES_CLAIM", "realm_access.roles").strip(),
            otel_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip() or None,
            otel_service_name=os.getenv("OTEL_SERVICE_NAME", "document-ai-api").strip(),
            mcp_tenant_id=os.getenv("MCP_TENANT_ID", "default").strip(),
            requests_per_minute=max(1, int(os.getenv("REQUESTS_PER_MINUTE", "120"))),
            max_active_jobs_per_tenant=max(
                1, int(os.getenv("MAX_ACTIVE_JOBS_PER_TENANT", "20"))
            ),
            clamav_host=os.getenv("CLAMAV_HOST", "").strip() or None,
            clamav_port=int(os.getenv("CLAMAV_PORT", "3310")),
            malware_scan_fail_closed=os.getenv(
                "MALWARE_SCAN_FAIL_CLOSED", "false"
            ).strip().lower() in {"1", "true", "yes", "on"},
            artifact_encryption_key=os.getenv("ARTIFACT_ENCRYPTION_KEY", "").strip() or None,
            artifact_encryption_key_id=os.getenv(
                "ARTIFACT_ENCRYPTION_KEY_ID", "primary"
            ).strip(),
            artifact_decryption_keys=cls._decryption_keys_from_environment(),
            deployment_environment=os.getenv(
                "DEPLOYMENT_ENVIRONMENT", "development"
            ).strip().lower(),
        )
