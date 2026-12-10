# Threads Hunter - AI Command Center

Nền tảng tự động hóa nội dung, dựng video và kiểm thử web tất cả trong một (5 module hoạt động độc lập), xây dựng trên **Python**, **FastAPI**, **Playwright**, **FFmpeg** và **Gemini AI**, thiết kế theo phong cách **Linear Dark Mode** tối ưu cho cả Desktop lẫn Mobile (iOS PWA).

<p align="center">
  <img src="docs/dashboard-preview.png" alt="Threads Dashboard" width="100%" />
</p>

## 5 Phân khu chức năng chính

### 1. Săn bài Threads (`Threads`)
- Tự động cuộn bảng tin hoặc tìm kiếm theo từ khóa chủ động bằng Playwright.
- Phân loại bài viết **Viral** (theo ngưỡng tim tùy chỉnh) và lọc **Nỗi đau / Nhu cầu** thực tế của người dùng.
- Hỗ trợ lọc nhanh, tìm kiếm nội dung, xuất file `.csv`, gửi thông báo tức thì về **Telegram Bot**, hoặc đẩy thẳng bài viết sang Video Studio.

### 2. Săn video TikTok (`TikTok`)
- Quét video xu hướng hoặc theo từ khóa với bộ lọc ngưỡng tim (`500`, `1K`, `5K`, `10K`) và nhận diện nỗi đau từ caption.
- Đồng bộ lưu trữ cục bộ bằng **SQLite** (tự động chống trùng lặp), hỗ trợ chế độ hiện trình duyệt PC để xử lý phiên đăng nhập/Captcha khi cần.

<p align="center">
  <img src="docs/tiktok-preview.png" alt="TikTok Dashboard" width="100%" />
</p>

### 3. Video Studio (`AI Motion` & `Auto-Edit Clip`)
Gồm 2 chế độ dựng video tích hợp chung khung xem trước và lịch sử quản lý:
- **AI Motion (Video hoạt họa UI 9:16):** Nhập ý tưởng hoặc dán bài Threads/TikTok/URL -> Gemini AI tự lên kịch bản nhiều cảnh -> render chuyển động HTML/CSS/SVG bằng Playwright + đọc giọng tiếng Việt (`edge-tts`) kèm bộ chuẩn hóa phát âm thuật ngữ (`AI`, `3D`, `4K`, `UI/UX`...) -> hỗ trợ **Chat Đạo diễn** để chỉnh sửa từng cảnh trực tiếp.
- **Auto-Edit Clip (Ghép video Recap / Montage):** Nạp 2-15 clip quay sẵn (`.mp4`, `.mov` iPhone, `.webm`) + nhạc nền -> FFmpeg tự động chuẩn hóa khung hình (`16:9 Ngang` hoặc `9:16 Dọc`), cắt độ dài đều tay, nối bằng hiệu ứng chuyển cảnh mượt (`xfade`), chèn chữ tiêu đề mở đầu / dẫn chuyện / câu kết tiếng Việt và tùy chọn lồng tiếng AI.

| AI Motion (9:16 UI Animation) | Auto-Edit Clip (Multi-Clip Montage) |
| :---: | :---: |
| <img src="docs/video-motion.png" alt="Video Studio AI Motion" width="100%" /> | <img src="docs/video-auto-edit.png" alt="Video Studio Auto-Edit" width="100%" /> |

### 4. QA Web Auditor (`QA Auditor`)
- Tự động kiểm thử website trên cả 2 khung hình **Desktop (1440x900)** và **Mobile (390x844)** bằng Playwright (tự cuộn chống bỏ sót ảnh Lazy-Load).
- Phát hiện chính xác lỗi Console JS, HTTP 404/500, ảnh vỡ, liên kết chết (`href="#"`), thẻ giá trống, lỗi SEO cơ bản và tràn ngang trên điện thoại.
- Chấm điểm kỹ thuật, phân tích UI/UX bằng AI và xuất báo cáo chuẩn Markdown (`.md`).

<p align="center">
  <img src="docs/qa-auditor.png" alt="QA Web Auditor" width="100%" />
</p>

### 5. Docs AI (`Docs AI`)
- Trích xuất dữ liệu có cấu trúc từ **Hóa đơn**, **CV / Hồ sơ**, **PDF** và **Ảnh tài liệu** (PNG, JPG, WEBP) trực tiếp trong RAM.
- Chuẩn hóa thành bảng dữ liệu rõ ràng và xuất file **Excel (`.xlsx`)** chỉ với một bấm.

<p align="center">
  <img src="docs/docs-ai.png" alt="Docs AI" width="100%" />
</p>

## Công nghệ sử dụng

- **Backend:** Python 3, FastAPI, Uvicorn, SQLite
- **Automation & Media:** Playwright, FFmpeg (`imageio-ffmpeg`), `edge-tts`
- **AI & Integration:** Google Gemini API, Telegram Bot API
- **Frontend:** HTML5, Tailwind CSS, Lucide Icons (Linear Dark Mode, Responsive Desktop & Mobile 390px)

## Cài đặt & Chạy cục bộ

1. **Clone dự án và cài thư viện:**
   ```bash
   git clone [https://github.com/dnh2506-del/threads-hunter.git](https://github.com/dnh2506-del/threads-hunter.git)
   cd threads-hunter
   pip install -r requirements.txt
   playwright install chromium
