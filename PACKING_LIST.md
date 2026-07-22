# Packet thông tin cho NetNam — Packing List

Cập nhật: 2026-07-22. Đây là bản rút gọn an toàn của project TranslatingProject,
đã loại bỏ mọi file chứa thông tin nhạy cảm / transcript cá nhân / ý tưởng product
chưa publish.

## Đường dẫn intake (đọc theo thứ tự này)

1. `PROJECT_CAPABILITY_REPORT.md` — matrix so sánh JD, evidence, giới hạn thật.
2. `README.md` — pitch chính + cách chạy demo không tốn API.
3. `AGENTS.md` — AI coding discipline + repair loop.
4. `HARNESS_ENGINEERING.md` — tài liệu kiến trúc + 6 bài tập học.
5. `PLATFORM_ENGINEERING.md` — architecture + commands + Docker compose + boundary.
6. `LONG_RUNNING_HARNESS.md` — case study 200 trang + page 29 incident.
7. `PRODUCTION_UPGRADE_2026-07-17.md` — fail-closed contract + key rotation + SLO.

## Verify nhanh (không tốn model API)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m book_translator demo
.\scripts\verify.cmd
```

Kết quả mong đợi:
- `outputs/harness-demo.bilingual.*` được tạo.
- `outputs/harness-demo.render-report.json` có `"final_ready": true`.
- `.demo/harness-events.jsonl` chứa 1 sự kiện `agent_call_retry`.
- 72 test pass, RAG eval Recall@3 = 0.9667, ML eval accuracy 0.90.

## Đã loại khỏi packet (an toàn)

- `.env` (real API key) — KHÔNG bao giờ gửi.
- `THREAD_HANDOFF.md`, `FULL_THREAD_TRANSCRIPT.md`,
  `00_START_HERE_NEW_ACCOUNT.md`, `THREAD_HANDOFF_BUNDLE_*.zip` — tài liệu
  handoff cá nhân giữa người dùng và assistant AI.
- `scripts/export_codex_visible_transcript.py` — script nội bộ xuất transcript.
- `.work/`, `outputs/`, `.demo/`, `.platform/` — checkpoint / state / output
  của các run dịch thật.
- `page_idx_*.png` — artifact debug cũ ở root.

## Cấu trúc packet

```
NetNam_Project_Packet/
├── book_translator/        # Python source (44 module .py + prompts/ + static/)
├── compose*.yaml (4 file)  # Docker overlay: core/identity/observability/security
├── deploy/kubernetes/       # Cloud-neutral manifests + NetworkPolicy + migration Job
├── deploy/CLOUD_RUNBOOK.md # Operations checklist
├── evals/                   # Translation + RAG + ML eval datasets
├── infra/                   # Grafana/Keycloak/OTel/Prometheus config
├── migrations/              # Alembic 0001/0002/0003
├── prompts/                 # 8 versioned prompt Markdown + audit SHA
├── scripts/                 # verify.cmd, container-e2e.ps1, load-smoke.py, drills
├── tests/                   # 14 test file, 72 test pass
├── .env.example             # Template config (placeholder only, no secrets)
├── .gitignore               # Show which paths stay local-only
├── .dockerignore
├── AGENTS.md                # Agent contract
├── alembic.ini
├── Dockerfile
├── HARNESS_ENGINEERING.md
├── LONG_RUNNING_HARNESS.md
├── PACKING_LIST.md          # File này
├── PLATFORM_ENGINEERING.md
├── PRODUCTION_UPGRADE_2026-07-17.md
├── PROJECT_CAPABILITY_REPORT.md
├── README.md
├── requirements.txt
├── requirements-windows.txt
└── run-poc.ps1
```

## Honest boundary (đừng ghi quá thực tế)

- Chưa có cloud deployment thật — cần provider/account/region/IAM/budget.
- Short local soak không phải sustained target capacity.
- Key rotation drill dùng temporary local store, chưa phải managed KMS.
- TAOCP release vẫn bị chặn bởi layout/review violations (xem P0 trong
  LONG_RUNNING_HARNESS.md) — không approve hàng loạt để làm đẹp số.
