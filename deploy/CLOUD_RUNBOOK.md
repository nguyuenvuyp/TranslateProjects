# Cloud-neutral deployment runbook

The manifests expect managed PostgreSQL with pgvector, managed Redis, S3-compatible object
storage, an OIDC provider, and an OTLP endpoint. Copy `secret.example.yaml` outside source
control, replace every value through the target cloud's secret manager, and never commit it.

1. Build and scan the container image.
2. Provision PostgreSQL/pgvector, Redis, object storage, OIDC, and telemetry privately.
3. Provision a reachable ClamAV service or approved equivalent. Production startup is fail-closed.
4. Apply `namespace.yaml` and inject secrets through the cloud secret operator.
   Set a versioned `ARTIFACT_ENCRYPTION_KEY_ID`; during rotation, put old key IDs and values in
   `ARTIFACT_DECRYPTION_KEYS_JSON` only until every artifact has been rewrapped.
5. Run the executable config contract before rollout:

   ```text
   python -m book_translator.production_readiness --report /tmp/readiness.json
   ```

   `DEPLOYMENT_ENVIRONMENT=production` also enforces this contract automatically in API and worker.
6. Replace `ghcr.io/replace/document-ai:latest` with an immutable digest.
7. Run Alembic as a one-off migration job; do not let multiple application replicas race.
8. Apply the remaining Kustomize resources.
9. Verify health, tenant isolation, object upload/download, queue delivery, worker lease
   recovery, RAG citations, dashboards, alerts, backup, and restore.
10. Run a target-specific soak/SLO gate and save its JSON report; local demo thresholds are not
    production capacity claims.

Actual deployment is intentionally not bound to AWS, Azure, GCP, or a NetNam private cloud
until the target, region, account, network, DNS, IAM, cost ceiling, and data-residency policy
are selected.
