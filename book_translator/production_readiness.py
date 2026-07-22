from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

from .platform_config import PlatformSettings


@dataclass(frozen=True)
class ReadinessFinding:
    code: str
    message: str
    remediation: str


@dataclass(frozen=True)
class ProductionReadinessReport:
    environment: str
    enforced: bool
    ready: bool
    blockers: tuple[ReadinessFinding, ...]
    controls: dict[str, bool | int | str]

    def as_dict(self) -> dict[str, object]:
        return {
            "environment": self.environment,
            "enforced": self.enforced,
            "ready": self.ready,
            "blocker_count": len(self.blockers),
            "blockers": [asdict(item) for item in self.blockers],
            "controls": self.controls,
        }


def _is_https(value: str | None) -> bool:
    return bool(value and urlparse(value).scheme.lower() == "https")


def _looks_like_placeholder(value: str | None) -> bool:
    if not value:
        return False
    lowered = value.lower()
    return any(
        marker in lowered
        for marker in (
            "local-development",
            "local-minio",
            "test-secret",
            "change-me",
            "changeme",
            "example-password",
        )
    )


def evaluate_production_readiness(
    settings: PlatformSettings,
) -> ProductionReadinessReport:
    production = settings.deployment_environment == "production"
    if not production:
        return ProductionReadinessReport(
            environment=settings.deployment_environment,
            enforced=False,
            ready=True,
            blockers=(),
            controls={
                "production_contract_enforced": False,
                "database_backend": settings.database_url.split(":", 1)[0],
                "storage_backend": settings.storage_backend,
                "auth_mode": settings.auth_mode,
            },
        )

    blockers: list[ReadinessFinding] = []

    def require(condition: bool, code: str, message: str, remediation: str) -> None:
        if not condition:
            blockers.append(ReadinessFinding(code, message, remediation))

    require(
        settings.database_url.startswith(("postgresql://", "postgresql+")),
        "database_not_postgresql",
        "Production requires PostgreSQL as the durable source of truth.",
        "Set DATABASE_URL to a managed or highly available PostgreSQL endpoint.",
    )
    require(
        bool(settings.redis_url),
        "redis_missing",
        "Production requires shared Redis coordination and rate limiting.",
        "Set REDIS_URL to a protected Redis service.",
    )
    require(
        settings.storage_backend == "s3",
        "storage_not_s3",
        "Production artifacts must use the S3-compatible storage backend.",
        "Set STORAGE_BACKEND=s3 and configure the selected object store.",
    )
    require(
        all((settings.s3_endpoint_url, settings.s3_access_key, settings.s3_secret_key)),
        "s3_configuration_incomplete",
        "The S3 endpoint and credentials are incomplete.",
        "Configure S3_ENDPOINT_URL, S3_ACCESS_KEY, and S3_SECRET_KEY through a secret store.",
    )
    require(
        not _looks_like_placeholder(settings.s3_secret_key),
        "placeholder_storage_secret",
        "The object-storage secret appears to be a development placeholder.",
        "Rotate it and inject the production value from a secret manager.",
    )
    require(
        settings.auth_mode == "oidc",
        "auth_not_oidc",
        "Production authentication must use OIDC.",
        "Set AUTH_MODE=oidc and configure an enterprise issuer and audience.",
    )
    require(
        _is_https(settings.oidc_issuer) and bool(settings.oidc_audience),
        "oidc_configuration_incomplete",
        "OIDC requires an HTTPS issuer and an explicit audience.",
        "Set OIDC_ISSUER=https://... and OIDC_AUDIENCE.",
    )
    require(
        settings.api_key is None,
        "development_api_key_enabled",
        "The development API-key authentication path is still configured.",
        "Remove PLATFORM_API_KEY when AUTH_MODE=oidc in production.",
    )
    require(
        settings.malware_scan_fail_closed and bool(settings.clamav_host),
        "malware_scan_not_fail_closed",
        "Upload malware scanning is not configured fail-closed.",
        "Set CLAMAV_HOST and MALWARE_SCAN_FAIL_CLOSED=true.",
    )
    require(
        bool(settings.artifact_encryption_key),
        "artifact_encryption_missing",
        "Client-side artifact encryption is disabled.",
        "Inject a 32-byte base64 ARTIFACT_ENCRYPTION_KEY from KMS/secrets.",
    )
    require(
        bool(settings.artifact_encryption_key_id),
        "artifact_key_id_missing",
        "The active artifact encryption key has no versioned key ID.",
        "Set ARTIFACT_ENCRYPTION_KEY_ID to a stable rotation identifier.",
    )
    require(
        bool(settings.otel_endpoint),
        "telemetry_export_missing",
        "Distributed telemetry export is disabled.",
        "Set OTEL_EXPORTER_OTLP_ENDPOINT to the production collector.",
    )
    if settings.s3_public_endpoint_url:
        require(
            _is_https(settings.s3_public_endpoint_url),
            "public_storage_endpoint_not_tls",
            "The public object-storage endpoint is not HTTPS.",
            "Expose presigned downloads only through an HTTPS endpoint.",
        )

    return ProductionReadinessReport(
        environment=settings.deployment_environment,
        enforced=True,
        ready=not blockers,
        blockers=tuple(blockers),
        controls={
            "production_contract_enforced": True,
            "database_postgresql": settings.database_url.startswith(
                ("postgresql://", "postgresql+")
            ),
            "redis_configured": bool(settings.redis_url),
            "storage_backend": settings.storage_backend,
            "auth_mode": settings.auth_mode,
            "malware_fail_closed": settings.malware_scan_fail_closed,
            "artifact_encryption": bool(settings.artifact_encryption_key),
            "artifact_key_id": settings.artifact_encryption_key_id or "missing",
            "previous_artifact_keys": len(settings.artifact_decryption_keys),
            "telemetry_export": bool(settings.otel_endpoint),
            "requests_per_minute": settings.requests_per_minute,
            "max_active_jobs_per_tenant": settings.max_active_jobs_per_tenant,
        },
    )


def enforce_production_readiness(settings: PlatformSettings) -> ProductionReadinessReport:
    report = evaluate_production_readiness(settings)
    if not report.ready:
        codes = ", ".join(item.code for item in report.blockers)
        raise RuntimeError(f"Production readiness contract failed: {codes}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate the fail-closed production configuration contract."
    )
    parser.add_argument("--report", type=Path, help="Optional JSON evidence output")
    args = parser.parse_args()
    report = evaluate_production_readiness(PlatformSettings.load())
    payload = json.dumps(report.as_dict(), ensure_ascii=False, indent=2) + "\n"
    print(payload, end="")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.report.with_suffix(args.report.suffix + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(args.report)
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
