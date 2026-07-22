# Production/JD upgrade evidence — 2026-07-17

## Outcome

This increment turns three production-readiness claims into executable controls:

1. API and worker fail closed on insecure production configuration.
2. Encrypted artifacts support versioned key rotation without making old objects unreadable.
3. Load checks produce machine-readable SLO evidence and fail the process on a breached gate.

It does not claim that the system is deployed to a real production cloud.

## 1. Executable production configuration contract

Entry point:

```powershell
python -m book_translator.production_readiness --report .\outputs\readiness.json
```

When `DEPLOYMENT_ENVIRONMENT=production`, both API and worker refuse to start if any required
control is missing:

- PostgreSQL durable database;
- shared Redis;
- S3-compatible object storage and non-placeholder secret;
- OIDC with HTTPS issuer and audience;
- development API key removed;
- ClamAV configured fail-closed;
- client-side artifact encryption and versioned key ID;
- OTLP telemetry endpoint;
- HTTPS public object-storage endpoint when one is configured.

The report exposes only control state, counts, key ID and blocker codes. It never serializes
API keys, object-store secrets or encryption keys.

Kubernetes sets `DEPLOYMENT_ENVIRONMENT=production`, so the manifests cannot silently start
with local-development defaults.

## 2. Artifact encryption rotation

New writes use:

```text
DOCENC2 | key-id-length | key-id | nonce | AES-256-GCM ciphertext
```

The key ID and object key are authenticated as associated data. Editing the envelope key ID
causes authentication failure even if two IDs accidentally point at identical key bytes.

Rotation flow:

1. Keep the new active key in `ARTIFACT_ENCRYPTION_KEY`.
2. Set its version in `ARTIFACT_ENCRYPTION_KEY_ID`.
3. Put old key IDs and values temporarily in `ARTIFACT_DECRYPTION_KEYS_JSON`.
4. Read and rewrite each old artifact under the active key.
5. Verify the inventory using a keyring that contains only the new key.
6. Remove old keys through the chosen secret/KMS process.

The reader remains compatible with unversioned `DOCENC1` objects. The local drill verifies
old read, rewrap, new-only read and ciphertext confidentiality:

```powershell
python -m book_translator.key_rotation_drill `
  --report .\outputs\key-rotation-drill-report.json
```

## 3. SLO/load evidence harness

Fixed gate:

```powershell
python .\scripts\load-smoke.py --requests 100 --concurrency 10 `
  --p95-ms 5000 --p99-ms 10000 --min-availability-percent 100 `
  --report .\outputs\load-smoke-report.json
```

Time-bounded soak:

```powershell
python .\scripts\load-smoke.py --duration-seconds 60 --concurrency 5 `
  --p95-ms 5000 --p99-ms 10000 --min-availability-percent 100 `
  --report .\outputs\soak-smoke-report.json
```

The JSON evidence records request count, concurrency, elapsed time, throughput, success/failure,
availability, error-budget consumption, mean, p50/p95/p99/max and status distribution.

Observed local results:

| Run | Availability | p95 | p99 | Result |
|---|---:|---:|---:|---|
| 100 requests, concurrency 10 | 100% | 4737.52 ms | 4984.83 ms | Pass |
| Isolated 15-second soak, concurrency 5 | 100% | 1833.58 ms | 1855.49 ms | Pass |
| 10-second soak contending with another load run | 100% | 5136.54 ms | 5136.54 ms | Fail |

The failed contention report is intentionally retained. It shows the harness rejects a latency
breach and also demonstrates why load tests must not unintentionally share the target.

## Verification evidence

```text
72/72 automated tests passed
translation eval passed
RAG retrieval eval passed: Recall@3 0.9667, MRR 0.9667
ML eval passed: accuracy 0.90, macro-F1 0.899
offline platform demo passed
artifact key-rotation drill passed
four Docker Compose config gates passed
Kustomize render passed
API and worker images rebuilt and recreated
final readiness: PostgreSQL=true, Redis=true, S3=true, malware scanner=true
container E2E passed on the rebuilt image
```

Container E2E job:

```text
a61dea55-2836-4a4d-9299-b635bf59c83d
status=succeeded
final_ready=true
rag_status=indexed
queue=redis
storage=s3
```

## Mapping to the NetNam JD

| JD area | New evidence |
|---|---|
| Automation | executable preflight, exit-code gates, atomic JSON reports |
| Cloud/Linux/Docker | production-aware Kubernetes config, Kustomize render, rebuilt container runtime |
| API integration | API startup is bound to an explicit security/infrastructure contract |
| Database/platform | production requires PostgreSQL + Redis instead of silently accepting local fallbacks |
| Harness Engineering | contract → verifier → evidence → fail/release decision applied to operations |
| Security | authenticated versioned encryption envelope, backward-compatible key rotation |
| DA/observability | latency distribution, availability, error budget and throughput evidence |
| Solution engineering | clear acceptance criteria, negative evidence, limitations and rollout procedure |

## Honest remaining limits

- No real provider/account/region/IAM/KMS/enterprise IdP was supplied, so there is no cloud
  deployment evidence.
- Fifteen seconds is a smoke soak, not a sustained capacity or endurance test.
- Rotation was verified in a temporary local object store and container, not against a managed
  KMS and production object inventory.
- Dependency/image vulnerability scanning and supply-chain signing are not yet evidenced.
- Git and remote CI remain outside scope by the user's earlier decision.
- TAOCP release remains blocked by the layout/review violations documented in
  `THREAD_HANDOFF.md`; platform improvements do not make that PDF final-ready.
