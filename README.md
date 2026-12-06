# Threads Hunter — Local Browser Automation & Pain-Point Radar

![Threads Hunter Dashboard](docs/dashboard-preview.png)

Công cụ tự động hóa trình duyệt cục bộ (Windows + Playwright) giúp săn bài viết **Viral** và **Nỗi đau / Nhu cầu tìm công cụ** trên `threads.com`, lưu trữ chống trùng lặp bằng SQLite, quản lý trực quan qua Web Dashboard chuẩn Linear Dark Mode và đẩy thông báo tức thì về Telegram.

---

## Tính năng nổi bật

- **Search Mode (Săn theo từ khóa chủ động)**: Nhập từ khóa bất kỳ (hoặc chọn nhanh từ preset) để quét trực tiếp trang kết quả tìm kiếm của Threads, giữ lại toàn bộ bài hợp lệ (bài đạt ngưỡng tim gắn nhãn Viral, các bài còn lại gắn nhãn Nỗi đau kèm lý do tìm kiếm).
- **Bộ lọc Viral & Nỗi đau tự nhiên**: Tự động chuẩn hóa lượt tim tiếng Anh/Việt (`100`, `1,2K`, `9 N`, `1,2 Tr`...) và phát hiện các cụm nhu cầu thực tế (`có web nào`, `tool nào`, `làm sao để`, `tự động hóa`, `xin link`...).
- **Headless Toggle (Chạy ngầm nhẹ máy)**: Hỗ trợ bật/tắt cửa sổ Chrome thật ngay trên Dashboard (giữ nguyên phiên đăng nhập tại `C:/threads_profile`).
- **Web Dashboard Linear Dark Mode**: Giao diện tối giản `#09090b`, icon Lucide nét mảnh, sắp xếp theo mới nhất / nhiều tim nhất, tìm kiếm theo nội dung hoặc `@tác_giả`, quy đổi chuẩn múi giờ Việt Nam (`UTC+7`).
- **Xuất CSV chuẩn Excel (UTF-8 BOM)**: Tải về toàn bộ danh sách đang lọc mà không lỗi font tiếng Việt.
- **Telegram Alert**: Gửi bài săn được về Telegram với định dạng HTML gọn đẹp, giữ nguyên emoji và kèm khối `<pre>/remix ...</pre>` để copy nhanh.

---

## Cấu trúc thư mục

```text
threads-hunter/
├── core/
│   ├── browser.py      # Mở Chrome/Chromium với persistent profile (C:/threads_profile)
│   ├── storage.py      # SQLite (hunter.db) chống trùng lặp, tìm kiếm & thống kê
│   └── notifier.py     # Gửi thông báo HTML qua Telegram Bot API
├── platforms/
│   └── threads.py      # Bộ quét Threads (cuộn tự nhiên, Search Mode, làm sạch text)
├── templates/
│   └── index.html      # Giao diện Web Dashboard (Tailwind CSS + Lucide Icons)
├── app.py              # Backend FastAPI điều khiển từ Web Dashboard
├── main.py             # Menu Terminal (đăng nhập lần đầu & săn nhanh qua CLI)
├── MO_DASHBOARD.bat    # Script chạy 1 chạm cho Windows (mở cổng 0.0.0.0:8000)
├── requirements.txt    # Danh sách thư viện Python
└── .env.example        # Mẫu cấu hình Telegram Bot Token & Chat ID
```

---

## Cài đặt & Sử dụng

### 1. Cài đặt thư viện
```powershell
py -m pip install -r requirements.txt
py -m playwright install chromium
```

### 2. Cấu hình Telegram
Tạo file `.env` từ file mẫu và điền thông tin Bot Telegram của bạn:
```powershell
Copy-Item .env.example .env
```
```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token_here
MY_CHAT_ID=your_telegram_chat_id_here
```

### 3. Đăng nhập Threads (lần đầu)
Chạy CLI để mở Chrome và đăng nhập tài khoản Threads (phiên đăng nhập được lưu tại `C:/threads_profile`):
```powershell
py main.py
```
Chọn **`1`**, đăng nhập xong quay lại Terminal nhấn `Enter`.

### 4. Khởi động Web Dashboard (1 chạm)
Nhấp đúp vào **`MO_DASHBOARD.bat`** hoặc chạy:
```powershell
py -m uvicorn app:app --host 0.0.0.0 --port 8000
```
- Trên máy tính: truy cập `http://localhost:8000`
- Trên điện thoại qua **Tailscale**: truy cập `http://<Tailscale-IP>:8000`
