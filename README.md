# FanSpace — Nền tảng Mạng xã hội Hội nhóm Chuyên biệt cho Creator

Nền tảng cộng đồng đa phương thức hỗ trợ nhà sáng tạo nội dung (Creator) xây dựng không gian sinh hoạt mang bản sắc riêng, tự động hóa phân cấp đặc quyền qua mô hình Bitmask RBAC trên Redis và tích hợp thanh toán gói hội viên cùng ủng hộ trực tiếp qua SePay Sandbox.

---

## Tính năng chính

- **Xác thực & Quản lý phiên (`FR-01`, `FR-03`)**: Đăng ký/đăng nhập qua Email + OTP 6 chữ số hoặc Google OAuth2, hỗ trợ liên kết tài khoản, mật khẩu băm `Argon2id`, JWT `HS256` kèm cơ chế xoay vòng Refresh Token và 1 phiên hoạt động trên mỗi nền tảng.
- **Khám phá & Quản trị Fandom (`FR-02`, `FR-04`, `FR-06`, `FR-07`)**: Trang khám phá công khai hỗ trợ tìm kiếm tiếng Việt không dấu (`unaccent` + `pg_trgm`), lọc danh mục, sắp xếp, quản lý hồ sơ, nội quy, mã mời và xét duyệt gia nhập.
- **Phân quyền Bitmask RBAC trên Redis (`FR-08`)**: Hệ thống phân quyền 16-bit chống leo thang thứ bậc, 3 mẫu điều hành viên chuẩn (`CO_HOST`, `CHAT_MODERATOR`, `VOICE_MODERATOR`), lưu cache bitmask trên Redis (`rbac:perm:{fandom_id}:{user_id}`) cho phép kiểm tra quyền $O(1)$ không truy vấn cơ sở dữ liệu khi cache hit và cập nhật tức thời dưới 1 giây.
- **Giao tiếp thời gian thực & Phòng thoại Agora (`FR-05`, `FR-10`, `FR-11`)**: Kênh thông báo một chiều, kênh thảo luận văn bản (Socket.IO, làm chậm nhịp chat `slowmode` trên Redis, biểu tượng cảm xúc/sticker độc quyền theo cấp hội viên) và phòng thoại trực tiếp qua **Agora RTC** (`OPEN_MIC` và `STAGE_ROOM` giơ tay phát biểu).
- **Kinh doanh Gói hội viên, Ủng hộ trực tiếp & Đối soát SePay 3 bên (`FR-09`)**:
  - Thiết lập tối đa 4 cấp gói hội viên (`2.000` – `100.000.000` VNĐ) và luồng **Ủng hộ trực tiếp (Direct Donation)** kèm thông báo vinh danh thời gian thực trong phòng giao lưu.
  - Đối soát 3 bên (Sản phẩm – Đơn hàng – Giao dịch) qua VietQR & Webhook SePay chế độ thử nghiệm (`HMAC-SHA256`, chống trùng lặp idempotency, khóa bi quan PostgreSQL `FOR UPDATE`, ân hạn 5 phút và đối soát thủ công).
  - Bảng xếp hạng vinh danh 2 tab (Tổng chi tiêu & Chuỗi gia hạn `streak`) được cache trên Redis (Sorted Set + Snapshot) và đồng bộ thời gian thực qua Socket.IO.

---

## Công nghệ sử dụng

- **Backend**: Python 3.12+, FastAPI (ASGI), python-socketio, SQLAlchemy 2.0 (`asyncpg`), Pydantic v2, Argon2id.
- **Frontend**: Flutter (Web / đa nền tảng), Provider, Dio, Agora Web SDK Bridge.
- **Cơ sở dữ liệu & Bộ nhớ đệm**: PostgreSQL 16 (`unaccent`, `pg_trgm`), Redis 7 (RBAC Bitmask Cache, Leaderboard Sorted Sets, OTP, Rate Limiter, Slowmode, trạng thái phòng thoại).
- **Dịch vụ tích hợp**: Cloudinary (lưu trữ ảnh/video), Agora RTC (âm thanh trực tiếp), SePay Sandbox (VietQR & Webhook đối soát), Google OAuth2.
- **Kiểm thử & Triển khai**: `pytest`, `K6`, `Artillery`, Docker Compose, Heroku.

---

## Yêu cầu môi trường & Cài đặt

### 1. Khởi động PostgreSQL và Redis bằng Docker Compose
```bash
docker compose up -d
```

### 2. Cấu hình và chạy Backend
```bash
cd backend
cp .env.example .env
# Điền các giá trị cấu hình cần thiết trong .env (không commit file .env)
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```
- Tài liệu API tương tác (Swagger UI): `http://localhost:8000/docs`
- Kiểm tra trạng thái dịch vụ: `http://localhost:8000/health`

### 3. Biến môi trường bắt buộc (trong `backend/.env`)
- `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `FRONTEND_URL`
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`
- `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET`
- `SEPAY_WEBHOOK_SECRET`, `SEPAY_SANDBOX_API_KEY`, `SEPAY_SANDBOX_BASE_URL`
- `AGORA_APP_ID`, `AGORA_APP_CERTIFICATE`

### 4. Khởi chạy Frontend Flutter (Web)
```bash
cd frontend
flutter pub get
flutter run -d chrome --web-port=3000
```

---

## Chạy bộ kiểm thử và đo hiệu năng

### Kiểm thử tự động Backend (`pytest`)
```bash
cd backend
.venv/bin/pytest tests/unit -q
.venv/bin/pytest tests/integration -q
```

### Kiểm thử tải & độ trễ (`K6`, `Artillery` và E2E Socket.IO)
Các khóa bí mật (`SECRET_KEY`, `SEPAY_WEBHOOK_SECRET`) được đọc trực tiếp từ `backend/.env` và xuất tạm ra `.benchmark.env` (cả hai đều nằm trong `.gitignore`):

```bash
# Bước 0: Khởi tạo dữ liệu mẫu & nạp biến môi trường từ .benchmark.env
PYTHONPATH=backend backend/.venv/bin/python benchmarks/seed_benchmark_fixture.py
set -a && source .benchmark.env && set +a

# 1. API không gian cộng đồng 200 RPS (p95 < 200ms)
k6 run benchmarks/k6/api_200rps.js

# 2. 1000 VU đọc phân quyền bitmask trên Redis + sửa vai trò đồng thời & đo lan truyền (< 1s)
k6 run benchmarks/k6/rbac_1000vu.js

# 3. Tải đọc bảng xếp hạng 200 RPS + đối soát SePay Webhook ký HMAC-SHA256 (p95 < 500ms)
k6 run benchmarks/k6/sepay_leaderboard_latency.js

# 4. Kênh trò chuyện thực tế (POST /messages + Socket.IO room) 200 RPS (p95 <= 150ms)
npx artillery run benchmarks/artillery/chat_socket_200rps.yml

# 5. Đo độ trễ đầu-cuối (E2E) từ REST/Webhook sang khách Socket.IO (chat < 150ms, vinh danh < 500ms)
PYTHONPATH=backend backend/.venv/bin/python benchmarks/measure_e2e_socket_latency.py
```
