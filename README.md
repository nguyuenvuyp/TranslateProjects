# 📚 Document AI — Hệ Thống Dịch Sách & Khôi Phục Layout Tự Động

**TranslatingProject** là nền tảng dịch thuật tài liệu PDF thông minh, tự động chuyển đổi sách và tài liệu đa ngôn ngữ sang dạng song ngữ (Bilingual PDF, Markdown, DOCX) mà vẫn giữ nguyên bố cục (layout), hình ảnh, và công thức toán học (LaTeX).

Hệ thống được thiết kế theo kiến trúc **Agent Harness** có khả năng tự khắc phục lỗi, lưu checkpoint tạm dừng/chạy tiếp, kiểm soát ngân sách API và tích hợp sẵn nền tảng microservices (FastAPI, PostgreSQL/pgvector, Redis, MinIO).

---

## ⚡ 1. Hướng Dẫn Chạy Nhanh (Quick Start)

### Bước 1: Cài đặt môi trường Python

Mở PowerShell tại thư mục dự án và chạy các lệnh sau:

```powershell
# Tạo môi trường ảo
python -m venv .venv

# Kích hoạt môi trường ảo
.\.venv\Scripts\Activate.ps1

# Cài đặt các thư viện phụ thuộc
pip install -r requirements.txt
```

### Bước 2: Cấu hình chìa khóa API (.env)

Tạo file `.env` từ file mẫu:

```powershell
Copy-Item .env.example .env
```

Mở file `.env` và điền key của bạn:
* **Dùng Google Gemini (Mặc định):** Điền API key vào `VERTEX_EXPRESS_API_KEY=AQ.Ab8...`
* **Dùng Model Local (Ollama / vLLM):** Đặt `LLM_BASE_URL=https://your-endpoint/v1` và chọn model phù hợp.

### Bước 3: Chạy dịch tài liệu

Thả file PDF bạn muốn dịch vào thư mục `input/` và chạy:

```powershell
# Dịch toàn bộ file (Tự động nhận diện ngôn ngữ nguồn ➔ Tiếng Việt)
python -m book_translator translate ".\input\sach-cua-ban.pdf"

# Hoặc chạy thử nghiệm nhanh 5 trang đầu tiên:
python -m book_translator translate ".\input\sach-cua-ban.pdf" --max-pages 5
```

Kết quả sau khi dịch xong sẽ nằm trong thư mục `outputs/` dưới dạng PDF song ngữ, file Markdown và file Word (DOCX).

---

## 🚀 2. Hướng Dẫn Sử Dụng CLI (Lệnh Thường Dùng)

### 🔹 1. Dịch tài liệu (Translate)

```powershell
# Dịch tùy chọn ngôn ngữ Nguồn (-s) và Đích (-t)
python -m book_translator translate ".\input\book.pdf" -s Japanese -t English

# Dịch thử nghiệm 10 trang đầu tiên
python -m book_translator translate ".\input\book.pdf" --max-pages 10

# Dịch thử nghiệm đúng các trang chỉ định (Ví dụ: trang 1, 5, 12)
python -m book_translator translate ".\input\book.pdf" --pages 1 5 12

# Dịch giới hạn N đoạn văn (POC siêu tiết kiệm)
python -m book_translator translate ".\input\book.pdf" --max-segments 3
```

### 🔹 2. Kiểm tra tài liệu & Kiểm tra tiến độ

```powershell
# Trích xuất và phân tích cấu trúc PDF mà không gọi AI (Miễn phí)
python -m book_translator inspect ".\input\book.pdf"

# Xem tiến độ dịch và trạng thái các trang đã hoàn thành
python -m book_translator status ".\input\book.pdf" --pages

# Danh sách các đoạn văn/trang gặp sự cố cần xem xét (Dead letters)
python -m book_translator dead-letters ".\input\book.pdf"
```

### 🔹 3. Chạy thử nghiệm Offline (Không tốn API)

```powershell
# Chạy demo kiểm thử luồng hoạt động với dữ liệu giả lập
python -m book_translator demo

# Chạy bộ test kiểm thử tự động (Regression Eval)
python -m book_translator eval

# Chạy toàn bộ cổng kiểm tra chất lượng (Verification Gates)
.\scripts\verify.cmd
```

---

## 🏗️ 3. Quy Trình Xử Lý Tài Liệu (Pipeline Overview)

Hệ thống xử lý tài liệu thông qua 7 bước tự động hóa khép kín:

| Bước | Thành phần | Vai trò & Nhiệm vụ |
| :--- | :--- | :--- |
| **1** | `DocumentService` | Trích xuất văn bản, tọa độ hình học, font chữ và phân đoạn (không tốn AI). |
| **2** | `BookAnalyzerAgent` | Phân tích tổng quan tác phẩm, xác định lĩnh vực, đối tượng đọc và văn phong. |
| **3** | `GlossaryAgent` | Trích xuất và xây dựng bộ thuật ngữ dùng chung cho toàn bộ cuốn sách. |
| **4** | `TranslatorAgent` | Dịch từng đoạn văn dựa trên bộ thuật ngữ và ngân sách bố cục (Layout Budget). |
| **5** | `LanguageEditorAgent` | Chỉnh sửa văn phong tự nhiên, đảm bảo đúng nghĩa và không bỏ sót ý. |
| **6** | `QAAgent` | Đối chiếu văn bản gốc và bản dịch, kiểm tra tính toàn vẹn của số liệu, URL, LaTeX. |
| **7** | `SceneReconstructor` | Xóa văn bản gốc, chèn văn bản dịch đúng tọa độ và xuất ra file PDF song ngữ. |

---

## 🧩 4. Các Tính Năng Kỹ Thuật Nổi Bật

* **Dịch Đa Ngôn Ngữ (Any-to-Any):** Hỗ trợ dịch giữa bất kỳ cặp ngôn ngữ nào (Anh, Việt, Nhật, Trung, Pháp, Đức, v.v.) với khả năng tự động nhận diện ngôn ngữ nguồn (`SOURCE_LANGUAGE=Auto`).
* **Khôi Phục Công Thức Toán (Math OCR & LaTeX Gate):** Tự động nhận diện công thức toán, chuyển đổi sang LaTeX và kiểm tra độ chính xác trước khi dựng lại glyph vector PDF.
* **Lưu Checkpoint Tự Động (Resumable):** Mọi tiến độ được lưu liên tục vào thư mục `.work/`. Nếu bị ngắt kết nối hoặc rớt mạng, hệ thống sẽ chạy tiếp từ điểm dừng mà không dịch lại từ đầu.
* **Cầu Chì Bảo Vệ (Circuit Breaker):** Tự động ngắt gọi API khi gặp lỗi hệ thống liên tiếp, tránh làm lãng phí chi phí API hoặc làm tràn RAM server local.
* **Hỗ Trợ Font Đa Ngữ (CJK & Unicode):** Tự động nạp các bộ font hệ thống (Arial, Segoe UI, Microsoft YaHei, DejaVu Sans) giúp hiển thị chính xác các ký tự đặc biệt.

---

## 📖 5. Tài Liệu Kỹ Thuật Chi Tiết

Dành cho nhà phát triển muốn tìm hiểu sâu hơn về kiến trúc hệ thống:

* 📋 **[AGENTS.md](AGENTS.md)** — Quy tắc an toàn, phạm vi hoạt động và quy trình sửa lỗi của Agent.
* ⚙️ **[HARNESS_ENGINEERING.md](HARNESS_ENGINEERING.md)** — Chi tiết kiến trúc Agent Harness, Retry Policy, Circuit Breaker và Verification Gates.
* 🌐 **[PLATFORM_ENGINEERING.md](PLATFORM_ENGINEERING.md)** — Kiến trúc Enterprise Platform (FastAPI, PostgreSQL, Redis, MinIO, OIDC/RBAC, Docker Compose).
* 📊 **[LONG_RUNNING_HARNESS.md](LONG_RUNNING_HARNESS.md)** — Case study xử lý và tối ưu chi phí cho sách dài (200+ trang).

---

## 📜 Giấy Phép & Bản Quyền

Dự án được duy trì và phát triển bởi đội ngũ nghiên cứu Document AI. Mọi đóng góp và báo lỗi xin vui lòng tạo Issue trên kho mã nguồn.
