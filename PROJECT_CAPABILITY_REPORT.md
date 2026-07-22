# Báo cáo năng lực dự án và khoảng cách với JD NetNam

Cập nhật: 2026-07-17. Báo cáo này tách rõ ba mức: **đã có code**, **đã có bằng chứng chạy**, và
**cần môi trường/external decision**. Không coi file cấu hình là bằng chứng production.

## Kết luận ngắn

Dự án hiện là một Document AI platform reference khá đầy đủ, không còn chỉ là script dịch PDF.
Nó chứng minh được LLM workflow, bounded agents, harness engineering, OCR/layout, API, SQL,
automation, hybrid RAG, vector schema, MCP, chatbot, analytics, ML baseline, Docker/Compose,
OIDC/RBAC, multi-tenancy, object storage, telemetry và cloud-neutral deployment manifests.

Pipeline TAOCP hiện dùng `hybrid-ocr-math-latex-v7`: candidate toán được nhận dạng theo batch
trang, công thức thuần được tái dựng thành vector PDF từ LaTeX đã validate, dòng prose/toán hỗn hợp được dịch với
span `$...$` bất biến, và source crop có hash chỉ còn là evidence/fallback có review.

Bằng chứng hiện tại:

- 72/72 automated tests pass.
- Offline platform demo đi hết upload/storage -> worker -> dịch -> render -> release -> RAG.
- RAG eval 30 câu: Recall@3 = 0,9667; MRR = 0,9667.
- Live Gemini semantic embedding smoke: document/query đều 256 chiều, finite.
- ML eval 40 mẫu: accuracy 0,90; macro-F1 0,899; model chỉ là candidate có governance.
- Bốn Compose topology (core, identity, observability, security) hợp lệ ở config gate.
- Container E2E đã đi hết PostgreSQL/pgvector, Redis, MinIO, worker, release, REST artifact,
  hybrid RAG, chat, analytics và metrics.
- Keycloak OIDC/RBAC, OpenTelemetry/Jaeger/Prometheus/Grafana và ClamAV đã chạy thật, tuần tự.
- Chaos check đã xác nhận Redis outage durability, stale-worker recovery, MinIO/PostgreSQL
  readiness recovery, ClamAV fail-closed và API restart persistence.
- Production preflight là executable contract: API/worker fail-closed khi production còn dùng
  SQLite/API key dev hoặc thiếu PostgreSQL, Redis, S3, OIDC, ClamAV fail-closed, encryption/key
  ID và OTLP.
- Local load gate: 100 request, concurrency 10, 100% availability, p95 4,738 giây và p99
  4,985 giây. Isolated soak 15 giây/concurrency 5: 50 request, 100% availability, p95 1,834
  giây. Một contention run fail p95 được giữ làm negative evidence.
- PostgreSQL dump/restore tạm giữ đúng 5 job và Alembic head; MinIO checksum-copy đủ 11 object.
- AES-256-GCM key-rotation drill pass: key ID/versioned envelope, đọc format `DOCENC1`, đọc khóa
  cũ trong transition, rewrap và xác nhận khóa mới tự đọc được sau khi bỏ khóa cũ.
- MCP stdio client thật discovery 5 tool và gọi status/search trả 3 citation.

Chưa được phép tuyên bố production hoàn chỉnh: short local soak không phải sustained target
capacity; restore/rotation chưa chạy theo lịch trên managed services; chưa có external enterprise
IdP/KMS. Cloud thật chưa triển khai vì chưa có lựa chọn provider/account/region/IAM/budget. Git
bị loại khỏi scope theo yêu cầu của anh.

## Ma trận so với JD

| Năng lực | Bằng chứng trong project | Trạng thái |
|---|---|---|
| AI/LLM | Gemini structured/vision calls, prompt registry, token/cost, fallback model | Mạnh |
| AI Agent | 6 role agents trong bounded workflow, tool/contract/budget/verifier | Mạnh cho workflow agent; không giả vờ là autonomous planner |
| Chatbot | Chat API/UI, session memory, citations, tenant isolation | Đã có |
| Machine Learning | TF-IDF + LogisticRegression, split/eval/report/artifact/governance | Baseline thực hành tốt; chưa phải production training program |
| Data Analytics | SQL KPI summary, retry/duration/status metrics, operations dashboard | Đã có nền tảng |
| Automation | CLI, worker, resume, idempotency, verify, preflight, SLO/rotation/restore evidence | Mạnh local; Git/CI remote ngoài scope |
| Cloud | Kubernetes manifests, migration Job, NetworkPolicy, runbook | Sẵn sàng để chọn cloud; chưa deploy tài khoản thật |
| Linux | WSL2 kernel, container image/manifests và runbook | Runtime đã chạy; kỹ năng shell/vận hành cá nhân vẫn cần luyện |
| Docker | Core + ba overlay đã build/run, health/E2E/chaos có evidence | Mạnh local |
| API integration | FastAPI/OpenAPI, upload/status/retry/cancel/artifact/RAG/chat/analytics | Mạnh |
| Database | SQLite dev, PostgreSQL, Alembic, locks/leases/audit, pgvector runtime | Mạnh local |
| Harness Engineering | Contract, retry, timeout, budget, trace, checkpoint, circuit breaker, DLQ, release gate, failover | Mạnh |
| AI coding tools | `AGENTS.md`, prompt Markdown, one-command verification, evidence discipline | Project hỗ trợ tốt; năng lực phỏng vấn phụ thuộc anh tự giải thích/làm lại |
| RAG | final-ready indexing, hybrid rerank, semantic provider, injection defense, 30-query eval | Khá mạnh |
| Vector Database | pgvector extension/schema/query và cited E2E retrieval | Đã chạy thật |
| MCP | 5 bounded tools, shared source of truth, tenant scope, stdio client E2E | Đã chạy thật |
| Security/platform | OIDC/JWKS/RBAC, tenant scope, quota/rate limit, fail-closed preflight, AES-GCM keyring/rotation | Implementation/test/drill tốt; KMS/IdP thật phụ thuộc tổ chức |
| Observability | Prometheus scrape, OTel export, Jaeger service discovery, Grafana health | Đã chạy thật |

## Harness engineering đã học qua project

1. Harness không phải prompt dài; nó là lớp kiểm soát model bằng contract, state, tool boundary,
   budget, retry, verifier và evidence.
2. Structured output phải được parse/validate; output sai contract không được đi tiếp.
3. Retry chỉ dành cho lỗi transient, có backoff/budget/circuit breaker; lỗi permanent phải dừng.
4. Long-running job cần checkpoint atomic, idempotency, lease/heartbeat, recovery và cancellation.
5. Model không tự quyết định release: deterministic QA và release gate mới có quyền giao artifact.
6. Quan sát được nghĩa là truy ra prompt version/SHA, model, attempt, latency, token, cost, lỗi và
   state transition—không chỉ in vài dòng log.
7. Eval phải có dataset, metric và threshold; giữ cả ca fail để thấy giới hạn thật.
8. RAG là pipeline ingest/chunk/embed/index/retrieve/rerank/cite/evaluate, không đồng nghĩa vector DB.
9. Redis là notification/cache/coordination, không thay PostgreSQL làm job truth.
10. MCP là protocol boundary cho tool có scope rõ; không tự biến workflow thành “agent thông minh”.
11. Multi-tenant phải xuyên suốt auth, DB query, object key, RAG, chat và analytics.
12. Production claim cần runtime evidence, security decision, load/restore drill và SLO—có YAML
    chưa đủ.

## Kiến thức anh còn cần luyện để thật sự đạt JD

Project có thể làm portfolio, nhưng code tồn tại không tự động biến thành kinh nghiệm cá nhân.
Anh còn cần tự tay thực hành và giải thích được:

- Tự tay lặp lại Docker/WSL shell, network, volume, health check, logs, exec và resource limits.
- Tự chạy `scripts/container-e2e.ps1`, giải thích từng failure/recovery và đọc dashboard.
- SQL thực chiến: tự giải thích transaction, index, query plan, lock, migration/rollback và
  tự lặp lại backup/restore drill.
- RAG chuyên sâu: chunk experiment, semantic false positives, nDCG/faithfulness/citation eval,
  reranker/model comparison và latency/cost trade-off.
- MCP lifecycle/transport/security và cấu hình thêm Codex/Claude/OpenCode làm host thực tế.
- Cloud thực tế: IAM least privilege, VPC, TLS, secret/KMS, managed database/object storage,
  budget alert, deployment/rollback.
- ML/data: data quality, leakage, imbalance, feature/model selection, drift và retraining gate.
- Giao tiếp solution engineer: discovery, vẽ architecture, estimate cost, nêu risk/trade-off,
  demo và viết acceptance criteria.

## Việc còn lại theo thứ tự

1. Mở rộng short local soak thành sustained load trên máy/cloud mục tiêu và định nghĩa SLO/capacity.
2. Thực hành key rotation + restore theo lịch với KMS/object store thật, inventory và rollback.
3. Cấu hình Codex/Claude/OpenCode làm MCP host tương tác để anh tự demo.
4. Nếu muốn cloud thật, anh chọn provider + account/project + region + ngân sách; sau đó mới tạo
   tài nguyên billable.
5. Git vẫn giữ nguyên ngoài scope.

Các hướng dẫn vận hành nằm ở `PLATFORM_ENGINEERING.md`, `HARNESS_ENGINEERING.md`,
`LONG_RUNNING_HARNESS.md`, `deploy/CLOUD_RUNBOOK.md`, và `AGENTS.md`.
