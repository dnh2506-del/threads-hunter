"""
core/auth.py
-------------
Xác thực bằng mã PIN cho Threads Hunter dashboard.

Cách hoạt động:
- Người dùng mở "/", nếu chưa có cookie hợp lệ -> middleware chuyển hướng
  sang "/login" (hoặc trả 401 JSON nếu là gọi /api/...).
- "/login" là trang HTML tĩnh, không cần đăng nhập mới xem được.
- POST "/api/login" nhận {"pin": "..."}; nếu đúng PIN (so trong .env),
  server tạo một "vé" (token) gồm hạn dùng + chữ ký HMAC bằng SESSION_SECRET,
  rồi set vào cookie HttpOnly. Từ đó trình duyệt tự gửi kèm cookie này cho
  MỌI request tới server (kể cả API, tải .xlsx, ảnh/video trong /static/...)
  mà không cần sửa bất kỳ hàm fetch() nào ở front-end.
- Cookie KHÔNG lưu mật khẩu, chỉ lưu "hạn dùng + chữ ký". Ai không biết
  SESSION_SECRET thì không tự tạo được chữ ký hợp lệ, nên không giả được cookie.
- Có khoá chặn khi nhập sai PIN quá nhiều lần liên tiếp từ một IP.

Biến môi trường cần thêm vào .env (và .env.example):
    DASHBOARD_PIN=đặt-một-mã-PIN-của-riêng-bạn
    SESSION_SECRET=một-chuỗi-ngẫu-nhiên-dài-tuỳ-ý
    SESSION_DAYS=30            # (tuỳ chọn) số ngày giữ đăng nhập, mặc định 30

Lưu ý bảo mật đã CỐ Ý đánh đổi để hợp với hoàn cảnh dùng thật của bạn:
- Server chạy qua HTTP thường qua Tailscale (chưa có HTTPS) nên cookie đặt
  secure=False. Điều này có nghĩa cookie đi qua mạng ở dạng không mã hoá
  tầng TLS - chấp nhận được trong phạm vi Tailscale riêng tư của bạn, nhưng
  đừng chạy kiểu này trên một server có IP công khai thật.
- Chưa chặn kiểu tấn công "DNS rebinding" ở tầng này (xem ghi chú trong
  platforms/web_auditor.py). Với quy mô cá nhân hiện tại thì ở mức chấp nhận được.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import quote

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

COOKIE_NAME = "th_session"
SESSION_DAYS = int(os.getenv("SESSION_DAYS", "30") or "30")
SESSION_SECONDS = SESSION_DAYS * 86400

# Những đường dẫn được phép truy cập khi CHƯA đăng nhập.
PUBLIC_PATHS = {"/login", "/api/login"}

_MAX_ATTEMPTS = 5
_LOCKOUT_WINDOW_SECONDS = 5 * 60  # 5 phút
_failed_attempts: dict[str, list[float]] = {}


def _get_secret() -> str:
    secret = os.getenv("SESSION_SECRET", "").strip()
    if secret:
        return secret
    # Chưa đặt SESSION_SECRET trong .env: tự sinh một secret tạm thời cho
    # phiên chạy này. An toàn hơn là KHÔNG ký được cookie (vì mọi cookie cũ
    # sẽ mất hiệu lực mỗi lần khởi động lại), còn hơn là chạy không khoá.
    secret = secrets.token_hex(32)
    os.environ["SESSION_SECRET"] = secret
    print(
        "⚠️  Chưa đặt SESSION_SECRET trong .env — Threads Hunter đang dùng "
        "một mã tạm sinh ngẫu nhiên (sẽ đổi mỗi lần khởi động lại server, "
        "khiến bạn phải đăng nhập lại). Hãy thêm SESSION_SECRET vào .env."
    )
    return secret


def _sign(payload: str) -> str:
    return hmac.new(_get_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def make_token() -> str:
    """Tạo 'vé' mới: hạn dùng (unix timestamp) + chữ ký HMAC."""
    expires_at = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires_at}.{_sign(expires_at)}"


def token_is_valid(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires_str, _, signature = token.partition(".")
    if not expires_str.isdigit():
        return False
    if not hmac.compare_digest(_sign(expires_str), signature):
        return False
    return int(expires_str) >= int(time.time())


def check_pin(pin: str) -> bool:
    """So PIN người dùng nhập với DASHBOARD_PIN trong .env (so an toàn thời gian)."""
    real_pin = os.getenv("DASHBOARD_PIN", "").strip()
    if not real_pin:
        # Chưa đặt PIN -> coi như không ai đăng nhập được (an toàn hơn là mở toang).
        return False
    return hmac.compare_digest(pin.strip(), real_pin)


def is_locked_out(client_ip: str) -> bool:
    now = time.time()
    attempts = [t for t in _failed_attempts.get(client_ip, []) if now - t < _LOCKOUT_WINDOW_SECONDS]
    _failed_attempts[client_ip] = attempts
    return len(attempts) >= _MAX_ATTEMPTS


def register_failed_attempt(client_ip: str) -> None:
    now = time.time()
    attempts = [t for t in _failed_attempts.get(client_ip, []) if now - t < _LOCKOUT_WINDOW_SECONDS]
    attempts.append(now)
    _failed_attempts[client_ip] = attempts


def clear_attempts(client_ip: str) -> None:
    _failed_attempts.pop(client_ip, None)


def set_session_cookie(response: Response) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=make_token(),
        max_age=SESSION_SECONDS,
        httponly=True,
        # Server chạy HTTP thường qua Tailscale (chưa có HTTPS) nên PHẢI để
        # secure=False, nếu không Safari trên iPhone sẽ không lưu cookie này.
        secure=False,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


class AuthMiddleware(BaseHTTPMiddleware):
    """Chặn mọi request (kể cả /static/...) nếu chưa có cookie hợp lệ."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS:
            return await call_next(request)

        token = request.cookies.get(COOKIE_NAME)
        if token_is_valid(token):
            return await call_next(request)

        if path.startswith("/api/"):
            return Response(
                content='{"detail":"Chưa đăng nhập hoặc phiên đã hết hạn. Mở lại trang để nhập mã PIN."}',
                status_code=401,
                media_type="application/json; charset=utf-8",
            )

        next_url = quote(path, safe="")
        return RedirectResponse(url=f"/login?next={next_url}")
