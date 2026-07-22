# Document AI Platform Engineering

The CLI translation pipeline is the content data plane. The platform layer wraps it with a
durable API, worker, database, queue, object storage, identity, retrieval, chat, analytics,
security controls, and operations telemetry.

## Architecture and source of truth

```text
REST / chat UI / MCP
          |
          v
 FastAPI + OIDC/RBAC + rate limit + malware scan
          |
          +------> PostgreSQL job/audit/chat state + pgvector chunks
          |                       ^
          +------> Redis wake-up  | final-ready documents only
          |                       |
          +------> MinIO objects  |
                                  |
 worker -> TranslationPipeline -> release gate -> RAG index
```

PostgreSQL is the durable source of truth. Redis is only a low-latency notification and
distributed rate-limit backend: database polling still finds jobs if Redis is unavailable.
PostgreSQL workers claim work with `FOR UPDATE SKIP LOCKED`; SQLite is the single-worker local
fallback. Every job transition produces an immutable audit event. Alembic migrations run at
startup under a PostgreSQL advisory lock.

The state machine is:

```text
queued -> running -> succeeded
                  -> review_required -> queued
                  -> failed          -> queued
queued/running -> cancellation request -> cancelled at a safe boundary
```

`succeeded` requires `release-report.json` to contain `final_ready=true`. Worker leases,
heartbeats, stale-job recovery, checkpoints, idempotency keys, retry budgets, circuit breaker,
dead letters, and cooperative cancellation protect long-running work.

## Local demo and verification

The platform demo spends no model calls and exercises persistence, worker retry, translation,
rendering, release, object storage, RAG indexing, and cited retrieval:

```powershell
.\.venv\Scripts\python.exe -m book_translator.platform_demo
.\scripts\verify.cmd
```

The verification command compiles the code, runs 72 tests, deterministic translation eval,
30-query RAG eval, the ML eval, the offline platform demo, and all available Compose config
gates. It also runs a temporary artifact key-rotation drill without exposing key material.

The real container integration gate uses PostgreSQL, Redis, MinIO, pgvector, the API image,
and the worker image while keeping model spend deterministic:

```powershell
.\scripts\container-e2e.ps1
```

Additional operational drills are explicit rather than part of every fast verification run:

```powershell
# Fixed dependency-aware readiness gate with JSON evidence
.\.venv\Scripts\python.exe .\scripts\load-smoke.py `
  --requests 100 --concurrency 10 --report .\outputs\load-smoke-report.json

# Time-bounded local soak; choose real SLOs for the target environment
.\.venv\Scripts\python.exe .\scripts\load-smoke.py `
  --duration-seconds 60 --concurrency 5 --p95-ms 5000 --p99-ms 10000 `
  --min-availability-percent 100 --report .\outputs\soak-smoke-report.json

# Restore pg_dump into a temporary database and checksum-copy every MinIO object
.\scripts\backup-restore-drill.ps1

# Verify keyring compatibility and rewrap in an isolated temporary store
.\.venv\Scripts\python.exe -m book_translator.key_rotation_drill `
  --report .\outputs\key-rotation-drill-report.json

# Evaluate the current environment's production configuration contract
.\.venv\Scripts\python.exe -m book_translator.production_readiness

# Run a real stdio MCP client against the server inside the API container
docker compose exec -T api python -m book_translator.mcp_e2e <job-id> --tenant-id <tenant>
```

To run API and worker directly with SQLite:

```powershell
.\.venv\Scripts\python.exe -m uvicorn book_translator.api:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\python.exe -m book_translator.worker
```

Use `http://127.0.0.1:8000/docs`, `/chat`, `/ops`, and `/metrics`.

## Docker Compose stacks

After Docker Desktop and WSL are running, start the core stack:

```powershell
docker compose up --build -d
docker compose ps
```

On this Windows installation, the Docker Desktop OS credential vault cannot enumerate an empty
credential set. If a public pull fails with `A specified logon session does not exist`, pre-pull
the pinned public images through the Engine API, then build from local images:

```powershell
.\.venv\Scripts\python.exe .\scripts\pull_public_images.py
docker compose build --pull=false
docker compose up -d --no-build --pull never
```

Core services are API, worker, PostgreSQL/pgvector, Redis, and MinIO. Extra stacks are
separate because the current machine has limited RAM:

```powershell
# Keycloak OIDC/RBAC
docker compose -f compose.yaml -f compose.identity.yaml --profile identity up --build -d

# OpenTelemetry Collector, Jaeger, Prometheus, Grafana
docker compose -f compose.yaml -f compose.observability.yaml --profile observability up --build -d

# ClamAV upload scanning in fail-closed mode
docker compose -f compose.yaml -f compose.security.yaml --profile security up --build -d
```

Run one overlay at a time for the demo machine. For production, replace every local default
password, keep secrets outside Compose, enable TLS, and size services separately.

## Identity, tenancy, and API controls

`AUTH_MODE=api_key` is for local development. `AUTH_MODE=oidc` validates RS256 access tokens
against issuer, audience, and JWKS. Tenant and roles are extracted from configurable claims.
Roles are `viewer`, `operator`, `tenant_admin`, and optional cross-tenant `platform_admin`.
All jobs, chunks, chat sessions, analytics, and artifacts are tenant-scoped.

`REQUESTS_PER_MINUTE` limits each tenant/user. Redis makes the counter shared across API
replicas; local memory is the development fallback. `MAX_ACTIVE_JOBS_PER_TENANT` caps queued
plus running jobs. Replaying the same idempotency key does not consume a second slot.

Uploads have byte limits, PDF validation, deterministic EICAR rejection, and optional ClamAV
stream scanning. Set `MALWARE_SCAN_FAIL_CLOSED=true` outside local development.

## Storage and encryption

`STORAGE_BACKEND=local` stores objects below `.platform/objects`. `s3` supports AWS S3 and
S3-compatible MinIO, including presigned downloads. Objects are namespaced as
`tenants/<tenant>/jobs/<job>/...`.

Set `ARTIFACT_ENCRYPTION_KEY` to a URL-safe-base64 encoding of 32 random bytes and assign its
stable version in `ARTIFACT_ENCRYPTION_KEY_ID`. New objects carry the non-secret key ID in a
`DOCENC2` envelope and use client-side AES-256-GCM. During rotation, make old keys temporarily
available through the JSON map `ARTIFACT_DECRYPTION_KEYS_JSON`; the service can read old
`DOCENC1` objects and versioned old objects while all artifacts are rewrapped under the active
key. Remove old keys only after the rewrap inventory passes. Object keys remain visible, but
bytes are authenticated and encrypted before reaching disk/S3. Encrypted objects are never
exposed by a raw presigned URL.

## Executable production contract

Local development remains permissive. When `DEPLOYMENT_ENVIRONMENT=production`, both API and
worker fail before startup unless the following controls are present: PostgreSQL, Redis,
S3-compatible storage without known placeholder credentials, OIDC with HTTPS issuer and
audience, no development API key, fail-closed malware scanning, artifact encryption with key
ID, and OTLP telemetry. The same sanitized report can be generated without starting services:

```powershell
python -m book_translator.production_readiness --report .\outputs\production-readiness.json
```

The report contains control state and blocker codes, never secret values. This is a deployment
guard, not proof that an external IdP, KMS, network, or managed service is correctly operated.

## RAG, chat, and ML

Only final-ready translations are indexed. Each chunk stores tenant, job, original page,
segment, source/translation, embedding provider/model/version, and a 256-dimensional vector.
Retrieval uses a hybrid vector-plus-lexical reranker and returns citations:

```text
<job-id>:p<source-page>:<segment-id>
```

The offline `feature-hash-v1` provider makes tests reproducible. The semantic provider uses
`gemini-embedding-001`; a live 256-dimensional document/query smoke test has passed. The
30-query regression gate currently has Recall@3 = 0.9667 and MRR = 0.9667. Retrieved text is
treated as untrusted data to reduce prompt-injection risk. Generated answers may cite only the
retrieved evidence set.

The chat API persists sessions, user/assistant messages, and citations. `/chat` is a lightweight
demo UI. The segment classifier is a governed candidate model (character TF-IDF + logistic
regression): accuracy 0.90 and macro-F1 0.899 on the checked-in 40-sample dataset. It may emit
review signals but cannot replace the deterministic LaTeX/evidence release policy.

## Observability, MCP, and cloud

Prometheus metrics expose HTTP latency/count and job-state gauges. Optional OpenTelemetry
exports FastAPI/SQLAlchemy traces to the collector; Jaeger and Grafana provide local views.
Harness JSONL traces retain prompt version/SHA, attempts, retries, failures, token usage,
active/fallback model, failover count, and optional USD cost estimates.

The MCP server exposes five tenant-bounded tools: submit, status, retry, cancel, and document
search. It calls the same service/database as REST and never creates another source of truth.

Cloud-neutral Kubernetes manifests and an operations checklist live under `deploy/`. An actual
cloud deployment deliberately requires an explicit provider, account/project, region, network,
IAM, KMS/secrets, data-residency, and budget decision because it creates billable external
resources.

## Verified boundary

The code, local and container runtimes, live semantic embedding call, and all Compose
configurations are verified. Core E2E completed through PostgreSQL/pgvector, Redis, MinIO,
release, REST artifact download, RAG, chat, analytics, and metrics. Keycloak OIDC/RBAC,
OpenTelemetry/Jaeger/Prometheus/Grafana, and ClamAV were started and checked sequentially.
Chaos checks verified Redis write durability and lease recovery, MinIO/PostgreSQL readiness
failure and recovery, ClamAV fail-closed behavior, and API restart persistence.
The upgraded local load gate completed 100 requests at concurrency 10 with zero failures,
100% availability, p95 4.738 seconds and p99 4.985 seconds against the dependency-aware
readiness route (local p95 threshold: 5 seconds). An isolated 15-second soak at concurrency 5
completed 50 requests with 100% availability, p95 1.834 seconds and p99 1.855 seconds. A
deliberately retained concurrent-contention run failed p95 (5.137 seconds), proving the gate
rejects a breached threshold instead of hiding it.
PostgreSQL dump/restore and MinIO object checksum-copy drills passed, and an MCP stdio client
discovered all five tools and retrieved three cited passages.

Public production readiness still requires organization-specific threat modeling, sustained
load at the target capacity, scheduled restore/rotation operations, enterprise IdP integration,
and the chosen cloud's managed security controls. Local preflight, short soak, restore, and key
rotation evidence must not be presented as a real cloud production deployment.
