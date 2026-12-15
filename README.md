# Threads Hunter - AI Command Center

Nền tảng tự động hóa nội dung, dựng video, kiểm thử web, bóc tách tài liệu và điều phối AI gồm **6 module** hoạt động trên nền **Python**, **FastAPI**, **Playwright**, **FFmpeg**, **SQLite**, **Gemini** và **Groq**, thiết kế theo phong cách **Linear Dark Mode** tối ưu cho cả Desktop lẫn Mobile (iOS PWA).

<p align="center">
  <img src="docs/ceo-ai.png" alt="CEO AI - AI Command Center" width="100%" />
</p>

## 6 Phân khu chức năng chính

### 1. CEO AI (`CEO AI`)
- Điều phối tuần tự **15 công cụ nội bộ** qua Native Function Calling (ưu tiên Google Gemini, tự động fallback sang Groq `openai/gpt-oss-120b` / `openai/gpt-oss-20b`).
- Áp dụng **whitelist tĩnh** chặn tuyệt đối mọi lệnh xóa dữ liệu và lớp chốt chặn chống prompt injection trước khi gửi thông báo Telegram.
- Hỗ trợ xử lý tệp đính kèm hoàn toàn trên RAM và render bảng Markdown an toàn trên giao diện chat.

### 2. Săn bài Threads (`Threads`)
- Tự động cuộn bảng tin hoặc tìm kiếm theo từ khóa chủ động theo viewport bằng Playwright.
- Phân loại bài viết **Viral** (ngưỡng tim tùy chỉnh) và khớp nỗi đau tiếng Việt không dấu theo ranh giới từ.
- Lọc sạch nhiễu DOM thật, tự phát hiện trạng thái bị chặn (`/login`, HTTP 429/403).
- Hỗ trợ lọc nhanh, xuất file `.csv`, gửi thông báo tức thì về Telegram Bot hoặc đẩy thẳng bài viết sang Video Studio.

<p align="center">
  <img src="docs/dashboard-preview.png" alt="Threads Dashboard" width="100%" />
</p>

### 3. Săn video TikTok (`TikTok`)
- Quét video xu hướng hoặc theo từ khóa bằng cơ chế chặn JSON API kết hợp fallback DOM, tách bạch lượt tim, lượt xem và bình luận.
- Khóa Chrome profile chống xung đột phiên chạy, tự phát hiện captcha, màn hình đăng nhập hoặc cửa sổ trình duyệt bị đóng.
- Lưu trữ cục bộ bằng **SQLite** tự động chống trùng lặp.

<p align="center">
  <img src="docs/tiktok-preview.png" alt="TikTok Dashboard" width="100%" />
</p>

### 4. Video Studio (`AI Motion` & `Auto-Edit Clip`)
Gồm 2 chế độ dựng video tích hợp chung khung xem trước và lịch sử quản lý:
- **AI Motion (Video hoạt họa UI 9:16):** Nhập ý tưởng hoặc dán bài viết/URL để AI lên kịch bản nhiều cảnh, render chuyển động HTML/CSS/SVG qua Playwright, đồng bộ A/V chính xác, highlight chữ thông minh theo số liệu và từ khóa, lồng tiếng Việt bằng `edge-tts` kèm chuẩn hóa phát âm thuật ngữ và hỗ trợ **Chat Đạo diễn** chỉnh sửa trực tiếp từng cảnh.
- **Auto-Edit Clip (Ghép video Recap / Montage):** Nạp 2-15 clip quay sẵn (`.mp4`, `.mov`, `.webm`) và nhạc nền, FFmpeg tự chuẩn hóa khung hình (`16:9` Ngang hoặc `9:16` Dọc), nối chuyển cảnh mượt bằng `xfade`, chèn tiêu đề/phụ đề tiếng Việt và tùy chọn lồng tiếng AI.

| AI Motion (9:16 UI Animation) | Auto-Edit Clip (Multi-Clip Montage) |
| :---: | :---: |
| <img src="docs/video-motion.png" alt="Video Studio AI Motion" width="100%" /> | <img src="docs/video-auto-edit.png" alt="Video Studio Auto-Edit" width="100%" /> |

### 5. QA Web Auditor (`QA Auditor`)
- Kiểm thử tự động trên cả **Desktop (1440x900)** và **Mobile (390x844)** bằng Playwright (tự cuộn chống bỏ sót ảnh Lazy-Load).
- Chống SSRF đầy đủ (fail-closed DNS, chặn IP nội bộ và redirect nguy hiểm), áp đặt hard timeout 90s.
- Thu thập **Navigation Timing** thật, phát hiện lỗi Console JS, HTTP 404/500, ảnh vỡ, liên kết chết, tràn ngang Mobile và nhận diện trang chặn Cloudflare/WAF.
- Chấm điểm UI/UX bằng AI Vision và xuất báo cáo chuẩn Markdown (`.md`).

<p align="center">
  <img src="docs/qa-auditor.png" alt="QA Web Auditor" width="100%" />
</p>

### 6. Docs AI (`Docs AI`)
- Trích xuất dữ liệu có cấu trúc từ **Hóa đơn**, **CV / Hồ sơ**, **PDF**, **Ảnh tài liệu** (PNG, JPG, WEBP) và **XML hóa đơn điện tử** hoàn toàn trên RAM.
- Tự động tách nhiều hóa đơn trong 1 tệp PDF, phát hiện hóa đơn trùng lặp và đối chiếu công thức cộng tiền / thuế VAT.
- Xuất file Excel (`.xlsx`) đơn lẻ hoặc gộp lô (batch).

<p align="center">
  <img src="docs/docs-ai.png" alt="Docs AI" width="100%" />
</p>

## Kiến trúc & Bảo mật

- **Xác thực Dashboard:** Bảo vệ bằng mã PIN (`DASHBOARD_PIN`), phiên đăng nhập sử dụng **HttpOnly Cookie** ký với `SESSION_SECRET`.
- **Chống SSRF (QA Auditor):** Phân giải DNS theo nguyên tắc fail-closed, chặn dải IP nội bộ/loopback và kiểm tra lại ở từng bước redirect.
- **Static Tool Whitelist (CEO AI):** Danh sách 15 công cụ cố định, chặn tuyệt đối các thao tác xóa dữ liệu và kiểm duyệt chống prompt injection trước khi gửi Telegram.
- **Che giấu bí mật (`_redact_secrets`):** Tự động lọc API key và token khỏi log cũng như nội dung trả về từ AI.
- **An toàn đồng thời & Sandbox:** Điều phối tiến trình quét/render bằng `WorkerLocks` tránh xung đột Chrome profile; chạy trình duyệt Playwright với `chromium_sandbox=True`.

## Công nghệ sử dụng

- **Backend:** Python 3, FastAPI, Uvicorn, SQLite, OpenPyXL
- **Automation & Media:** Playwright, FFmpeg (`imageio-ffmpeg`), `edge-tts`, Pillow
- **AI & Integration:** Google Gemini API, Groq API, Telegram Bot API
- **Frontend:** HTML5, Tailwind CSS, Lucide Icons (Linear Dark Mode, Responsive Desktop & Mobile 390px)

## Cài đặt & Chạy cục bộ

1. **Clone dự án và cài thư viện:**
   ```bash
   git clone https://github.com/dnh2506-del/threads-hunter.git
   cd threads-hunter
   pip install -r requirements.txt
   playwright install chromium
   ```

2. **Cấu hình biến môi trường:**
   Sao chép `.env.example` thành `.env` và điền các biến cần dùng:
   - `GEMINI_API_KEY`, `GROQ_API_KEY`: khóa API cho CEO AI, Video Studio, QA Auditor và Docs AI.
   - `TELEGRAM_BOT_TOKEN`, `MY_CHAT_ID`: cấu hình bot nhận thông báo Telegram.
   - `CHROME_PROFILE_PATH`, `TIKTOK_PROFILE_PATH`: đường dẫn lưu hồ sơ Chrome riêng cho Threads và TikTok.
   - `DASHBOARD_PIN`, `SESSION_SECRET`, `SESSION_DAYS`: cấu hình mã PIN và thời hạn phiên đăng nhập Dashboard.

3. **Khởi chạy server cục bộ:**
   ```bash
   uvicorn app:app --host 0.0.0.0 --port 8000
   ```
   Trên Windows có thể khởi chạy nhanh bằng `MO_DASHBOARD.bat`, sau đó truy cập `http://localhost:8000`.
