import base64
import copy
import hashlib
import io
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageOps, UnidentifiedImageError

load_dotenv()

MAX_FILE_BYTES = 15 * 1024 * 1024  # 15 MB
GEMINI_INLINE_PDF_MAX_BYTES = int(14.5 * 1024 * 1024)
GEMINI_INLINE_IMAGE_MAX_BYTES = 14 * 1024 * 1024
GROQ_IMAGE_COMPRESS_THRESHOLD = int(2.5 * 1024 * 1024)
GROQ_IMAGE_MAX_BYTES = int(2.8 * 1024 * 1024)

TOTAL_BUDGET_SECONDS = 75.0
GEMINI_PDF_TIMEOUT = 50
GEMINI_IMAGE_TIMEOUT = 35
GROQ_IMAGE_TIMEOUT = 25
OPENROUTER_IMAGE_TIMEOUT = 35

DEFAULT_GEMINI_MODELS: tuple[str, ...] = ("gemini-4-hydrogen", "gemini-3.6-flash")

ALLOWED_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".xml": "application/xml",
}

MODE_LABELS = {
    "invoice": "Hóa đơn / Biên lai",
    "cv": "CV / Hồ sơ",
    "general": "Tài liệu chung",
}

_EXCEL_MODE_LABELS = {
    "invoice": "Hóa đơn",
    "cv": "CV",
    "general": "Tổng quát",
}

ITEM_STANDARD_FIELDS: tuple[str, ...] = (
    "Tên hàng hóa, dịch vụ",
    "ĐVT",
    "Số lượng",
    "Đơn giá",
    "Thành tiền",
    "Thuế suất (%)",
)

ITEM_FIELD_ALIASES: dict[str, str] = {
    "tên hàng": "Tên hàng hóa, dịch vụ",
    "tên hàng/dịch vụ": "Tên hàng hóa, dịch vụ",
    "tên hàng hóa": "Tên hàng hóa, dịch vụ",
    "tên hàng hóa, dịch vụ": "Tên hàng hóa, dịch vụ",
    "tên hàng hóa dịch vụ": "Tên hàng hóa, dịch vụ",
    "tên sản phẩm": "Tên hàng hóa, dịch vụ",
    "sản phẩm": "Tên hàng hóa, dịch vụ",
    "dịch vụ": "Tên hàng hóa, dịch vụ",
    "mô tả": "Tên hàng hóa, dịch vụ",
    "thhdvu": "Tên hàng hóa, dịch vụ",
    "đvt": "ĐVT",
    "đơn vị tính": "ĐVT",
    "đơn vị": "ĐVT",
    "dvt": "ĐVT",
    "dvtinh": "ĐVT",
    "sl": "Số lượng",
    "số lượng": "Số lượng",
    "so luong": "Số lượng",
    "qty": "Số lượng",
    "quantity": "Số lượng",
    "sluong": "Số lượng",
    "đơn giá": "Đơn giá",
    "don gia": "Đơn giá",
    "dgia": "Đơn giá",
    "thành tiền": "Thành tiền",
    "thanh tien": "Thành tiền",
    "thtien": "Thành tiền",
    "thuế suất (%)": "Thuế suất (%)",
    "thuế suất": "Thuế suất (%)",
    "vat (%)": "Thuế suất (%)",
    "tsuat": "Thuế suất (%)",
}

INVOICE_STANDARD_FIELDS: tuple[str, ...] = (
    "Ký hiệu",
    "Mẫu số",
    "Số hóa đơn",
    "Ngày lập",
    "Mã tra cứu",
    "Đơn vị bán",
    "MST người bán",
    "Đơn vị mua",
    "MST người mua",
    "Tiền trước thuế",
    "Thuế suất (%)",
    "Tiền thuế GTGT",
    "Tổng thanh toán",
)

FIELD_ALIASES: dict[str, str] = {
    "ký hiệu": "Ký hiệu",
    "ký hiệu hóa đơn": "Ký hiệu",
    "ký hiệu hđ": "Ký hiệu",
    "khhdon": "Ký hiệu",
    "serial": "Ký hiệu",
    "series": "Ký hiệu",
    "mẫu số": "Mẫu số",
    "mẫu số hóa đơn": "Mẫu số",
    "ký hiệu mẫu số": "Mẫu số",
    "khmshdon": "Mẫu số",
    "form no": "Mẫu số",
    "số hóa đơn": "Số hóa đơn",
    "số hđ": "Số hóa đơn",
    "số hd": "Số hóa đơn",
    "shdon": "Số hóa đơn",
    "số chứng từ": "Số hóa đơn",
    "mã đơn hàng": "Số hóa đơn",
    "invoice no": "Số hóa đơn",
    "invoice number": "Số hóa đơn",
    "ngày lập": "Ngày lập",
    "ngày hóa đơn": "Ngày lập",
    "ngày phát hành": "Ngày lập",
    "ngày": "Ngày lập",
    "nlap": "Ngày lập",
    "date": "Ngày lập",
    "invoice date": "Ngày lập",
    "mã tra cứu": "Mã tra cứu",
    "mã cơ quan thuế": "Mã tra cứu",
    "mccqt": "Mã tra cứu",
    "mã cqt": "Mã tra cứu",
    "mã xác thực": "Mã tra cứu",
    "mã nhận hóa đơn": "Mã tra cứu",
    "đơn vị bán": "Đơn vị bán",
    "nhà cung cấp": "Đơn vị bán",
    "người bán": "Đơn vị bán",
    "tên người bán": "Đơn vị bán",
    "tên đơn vị bán": "Đơn vị bán",
    "công ty bán": "Đơn vị bán",
    "ncc": "Đơn vị bán",
    "seller": "Đơn vị bán",
    "vendor": "Đơn vị bán",
    "merchant": "Đơn vị bán",
    "mst người bán": "MST người bán",
    "mst bán": "MST người bán",
    "mst": "MST người bán",
    "mã số thuế": "MST người bán",
    "mã số thuế người bán": "MST người bán",
    "mst nhà cung cấp": "MST người bán",
    "seller tax code": "MST người bán",
    "đơn vị mua": "Đơn vị mua",
    "khách hàng": "Đơn vị mua",
    "người mua": "Đơn vị mua",
    "tên người mua": "Đơn vị mua",
    "tên đơn vị mua": "Đơn vị mua",
    "công ty mua": "Đơn vị mua",
    "buyer": "Đơn vị mua",
    "customer": "Đơn vị mua",
    "mst người mua": "MST người mua",
    "mst mua": "MST người mua",
    "mst khách hàng": "MST người mua",
    "mã số thuế người mua": "MST người mua",
    "buyer tax code": "MST người mua",
    "tiền trước thuế": "Tiền trước thuế",
    "tổng tiền trước thuế": "Tiền trước thuế",
    "cộng tiền hàng": "Tiền trước thuế",
    "tiền hàng": "Tiền trước thuế",
    "tổng tiền hàng": "Tiền trước thuế",
    "tổng chưa thuế": "Tiền trước thuế",
    "subtotal": "Tiền trước thuế",
    "tgtcthue": "Tiền trước thuế",
    "thuế suất (%)": "Thuế suất (%)",
    "thuế suất": "Thuế suất (%)",
    "thuế suất gtgt": "Thuế suất (%)",
    "vat (%)": "Thuế suất (%)",
    "vat%": "Thuế suất (%)",
    "% vat": "Thuế suất (%)",
    "tsuat": "Thuế suất (%)",
    "tiền thuế gtgt": "Tiền thuế GTGT",
    "thuế vat": "Tiền thuế GTGT",
    "thuế gtgt": "Tiền thuế GTGT",
    "tiền thuế": "Tiền thuế GTGT",
    "vat": "Tiền thuế GTGT",
    "tgtthue": "Tiền thuế GTGT",
    "tổng thanh toán": "Tổng thanh toán",
    "tổng tiền": "Tổng thanh toán",
    "tổng cộng": "Tổng thanh toán",
    "tổng cộng tiền thanh toán": "Tổng thanh toán",
    "thành tiền thanh toán": "Tổng thanh toán",
    "tổng tiền thanh toán": "Tổng thanh toán",
    "tổng phải trả": "Tổng thanh toán",
    "total": "Tổng thanh toán",
    "grand total": "Tổng thanh toán",
    "tgtttbso": "Tổng thanh toán",
}

_MODE_PROMPTS = {
    "invoice": (
        "Hãy trích xuất thông tin từ HÓA ĐƠN / BIÊN LAI này thành JSON thuần (không kèm giải thích).\n"
        "Nếu tệp PDF chỉ có 1 hóa đơn, trả về cấu trúc JSON sau:\n"
        "{\n"
        '  "doc_status": "Hợp lệ" hoặc "Sai loại tài liệu",\n'
        '  "title": "Tên ngắn gọn (ví dụ: Hóa đơn - Tên đơn vị bán)",\n'
        '  "summary": "Tóm tắt ngắn gọn nội dung hóa đơn 1-2 câu bằng tiếng Việt",\n'
        '  "fields": {\n'
        '    "Ký hiệu": "...",\n'
        '    "Mẫu số": "...",\n'
        '    "Số hóa đơn": "...",\n'
        '    "Ngày lập": "dd/mm/yyyy",\n'
        '    "Mã tra cứu": "...",\n'
        '    "Đơn vị bán": "...",\n'
        '    "MST người bán": "...",\n'
        '    "Đơn vị mua": "...",\n'
        '    "MST người mua": "...",\n'
        '    "Tiền trước thuế": "...",\n'
        '    "Thuế suất (%)": "...",\n'
        '    "Tiền thuế GTGT": "...",\n'
        '    "Tổng thanh toán": "..."\n'
        "  },\n"
        '  "items": [\n'
        '    {"Tên hàng hóa, dịch vụ": "...", "ĐVT": "...", "Số lượng": "...", "Đơn giá": "...", "Thành tiền": "...", "Thuế suất (%)": "..."}\n'
        "  ]\n"
        "}\n"
        "Nếu tệp PDF chứa NHIỀU hóa đơn riêng biệt (ví dụ nhiều trang là nhiều hóa đơn khác nhau), hãy trả về:\n"
        '{\n  "doc_status": "Hợp lệ",\n  "documents": [ { "doc_status": "Hợp lệ", "title": "...", "summary": "...", "fields": { ... }, "items": [ ... ] } ]\n}\n'
        "Tuyệt đối KHÔNG gộp lẫn dòng hàng của các hóa đơn khác nhau.\n"
        'QUY TẮC Ngày lập: luôn chuẩn hóa về định dạng dd/mm/yyyy nếu có ngày.\n'
        'QUY TẮC doc_status: Mọi ảnh chụp màn hình chi tiết đơn hàng, đơn đã sử dụng deal, biên lai thanh toán từ ShopeeFood, Grab, Shopee, TikTok Shop, MoMo, chuyển khoản ngân hàng... có tên quán/nhà cung cấp và số tiền thanh toán đều là "Hợp lệ". Chỉ đặt "Sai loại tài liệu" khi ảnh/PDF hoàn toàn không liên quan đến mua bán/thanh toán (ví dụ: ảnh chụp giao diện app khác, ảnh trang trắng, ảnh phong cảnh, thời khóa biểu, CV...).\n'
        'Nếu trường nào không có trong tài liệu, điền "".'
    ),
    "cv": (
        "Hãy trích xuất thông tin từ CV / HỒ SƠ ỨNG VIÊN này thành JSON thuần (không kèm giải thích).\n"
        "Cấu trúc JSON bắt buộc:\n"
        "{\n"
        '  "doc_status": "Hợp lệ" hoặc "Sai loại tài liệu",\n'
        '  "title": "CV - Họ tên ứng viên (Vị trí)",\n'
        '  "summary": "Tóm tắt năng lực nổi bật của ứng viên 2-3 câu bằng tiếng Việt",\n'
        '  "fields": {\n'
        '    "Họ tên": "...",\n'
        '    "Vị trí ứng tuyển": "...",\n'
        '    "Email": "...",\n'
        '    "SĐT": "...",\n'
        '    "Học vấn": "...",\n'
        '    "Kinh nghiệm": "...",\n'
        '    "Kỹ năng chính": "...",\n'
        '    "Điểm nổi bật": "..."\n'
        "  },\n"
        '  "items": [\n'
        '    {"Giai đoạn/Đơn vị": "...", "Vai trò": "...", "Thành tích chính": "..."}\n'
        "  ]\n"
        "}\n"
        'QUY TẮC doc_status: Nếu ảnh/PDF KHÔNG PHẢI CV / hồ sơ xin việc (ví dụ: ảnh chụp màn hình, hóa đơn, ảnh phong cảnh), bắt buộc đặt "doc_status": "Sai loại tài liệu". Ngược lại đặt "Hợp lệ".\n'
        'Nếu trường nào không có trong tài liệu, điền "".'
    ),
    "general": (
        "Hãy trích xuất thông tin chính từ TÀI LIỆU / HỢP ĐỒNG này thành JSON thuần (không kèm giải thích).\n"
        "Cấu trúc JSON bắt buộc:\n"
        "{\n"
        '  "doc_status": "Hợp lệ",\n'
        '  "title": "Tiêu đề ngắn gọn của tài liệu",\n'
        '  "summary": "Tóm tắt nội dung cốt lõi 2-3 câu bằng tiếng Việt",\n'
        '  "fields": {\n'
        '    "Tiêu đề": "...",\n'
        '    "Loại tài liệu": "...",\n'
        '    "Ngày/Số hiệu": "...",\n'
        '    "Các bên liên quan": "...",\n'
        '    "Tóm tắt chính": "..."\n'
        "  },\n"
        '  "items": [\n'
        '    {"Hạng mục/Mục thông tin": "...", "Giá trị/Chi tiết": "..."}\n'
        "  ]\n"
        "}\n"
        'Nếu trường nào không có trong tài liệu, điền "".'
    ),
}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_XXE_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_HEADER_RE = re.compile(rb"(?i)^(?:<\?xml\b|<(?:[a-z0-9_.-]+:)?(?:hdon|tdiep)\b)")
_MST_WEIGHTS = (31, 29, 23, 19, 17, 13, 7, 5, 3)

_STATE_LOCK = threading.Lock()
_MODEL_COOLDOWN: dict[str, tuple[float, str]] = {}
_TIMEOUT_STREAK: dict[str, tuple[int, float]] = {}
_TIMEOUT_STREAK_TTL_SECONDS = 300.0
_EXTRACTION_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_CACHE_MAX_ITEMS = 20
_HEAVY_FILE_TIMEOUT_BYTES = 5 * 1024 * 1024
_MAX_IMAGE_PIXELS = 90_000_000

_COOLDOWN_RPM_SECONDS = 60.0
_COOLDOWN_RPD_SECONDS = 600.0
_COOLDOWN_TRANSIENT_SECONDS = 45.0


class _ApiHttpError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        message: str,
        retry_after: float | None = None,
        raw_body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.raw_body = raw_body


class _ApiTimeoutError(RuntimeError):
    pass


def _get_gemini_models() -> tuple[str, ...]:
    raw = os.getenv("GEMINI_DOCS_MODELS", "").strip()
    if raw:
        parsed = tuple(m.strip() for m in raw.split(",") if m.strip())
        if parsed:
            return parsed
    return DEFAULT_GEMINI_MODELS


def _redact_secrets(text: str) -> str:
    """Ensure API keys or auth tokens never appear in error messages."""
    cleaned = re.sub(r"([?&]key=)[^&\s]+", r"\1[REDACTED]", str(text or ""), flags=re.IGNORECASE)
    cleaned = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(bot)[0-9]{5,}:[A-Za-z0-9_\-]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"(th_session=)[^;\s]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    for env_name in (
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "OPENROUTER_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "SESSION_SECRET",
        "DASHBOARD_PIN",
    ):
        val = os.getenv(env_name, "").strip()
        if val and len(val) > 4:
            cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned


def _reset_timeout_streak(model_key: str) -> None:
    with _STATE_LOCK:
        _TIMEOUT_STREAK.pop(model_key, None)


def _extract_retry_delay_seconds(full_body: str, header_retry_after: str | None = None) -> float | None:
    if header_retry_after:
        try:
            val = float(header_retry_after.strip())
            if val > 0:
                return val
        except ValueError:
            pass
    if full_body:
        m_json = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', full_body, re.IGNORECASE)
        if m_json:
            try:
                return float(m_json.group(1))
            except ValueError:
                pass
        m_prose = re.search(r"Please retry in\s+(\d+(?:\.\d+)?)s", full_body, re.IGNORECASE)
        if m_prose:
            try:
                return float(m_prose.group(1))
            except ValueError:
                pass
    return None


def _cooldown_remaining(model_key: str) -> tuple[float, str]:
    now = time.monotonic()
    with _STATE_LOCK:
        entry = _MODEL_COOLDOWN.get(model_key)
        if not entry:
            return 0.0, ""
        until, reason = entry
        if now >= until:
            _MODEL_COOLDOWN.pop(model_key, None)
            return 0.0, ""
        return until - now, reason


def _mark_cooldown_if_needed(
    model_key: str,
    exc: Exception,
    err_msg: str,
    *,
    file_size: int = 0,
) -> None:
    classify_text = exc.raw_body if (isinstance(exc, _ApiHttpError) and exc.raw_body) else err_msg
    lower = classify_text.lower()
    dur = 0.0
    reason = ""

    is_timeout = (
        isinstance(exc, (_ApiTimeoutError, TimeoutError, socket.timeout))
        or "timeout" in err_msg.lower()
        or "timed out" in err_msg.lower()
    )

    if isinstance(exc, _ApiHttpError):
        code = exc.status_code
        if code == 429:
            has_minute = any(tok in lower for tok in ("perminute", "per_minute", "per minute", "rpm", "minute"))
            has_day = any(tok in lower for tok in ("perday", "per_day", "per day", "daily", "rpd", "limit: 0", "limit:0"))
            if has_day:
                raw_ra = exc.retry_after if (exc.retry_after is not None and exc.retry_after > 0) else 0.0
                dur = max(_COOLDOWN_RPD_SECONDS, min(raw_ra, 3600.0))
                reason = f"429 hết quota ngày ({int(round(dur))}s)"
            elif exc.retry_after is not None and exc.retry_after > 0:
                dur = max(10.0, min(exc.retry_after, 3600.0))
                if has_minute:
                    reason = f"429 giới hạn phút ({int(round(dur))}s)"
                else:
                    reason = f"429 Retry-After ({int(round(dur))}s)"
            elif has_minute:
                dur = _COOLDOWN_RPM_SECONDS
                reason = "429 giới hạn phút (60s)"
            elif "quota" in lower:
                dur = _COOLDOWN_RPD_SECONDS
                reason = "429 hết quota ngày (600s)"
            else:
                dur = _COOLDOWN_RPM_SECONDS
                reason = "429 giới hạn phút (60s)"
        elif code == 404:
            dur = _COOLDOWN_RPD_SECONDS
            reason = "404 không khả dụng (600s)"
        elif code == 503:
            dur = _COOLDOWN_TRANSIENT_SECONDS
            reason = "503 quá tải (45s)"
    elif is_timeout:
        if file_size > _HEAVY_FILE_TIMEOUT_BYTES:
            return
        now = time.monotonic()
        with _STATE_LOCK:
            prev = _TIMEOUT_STREAK.get(model_key)
            if prev is not None and (now - prev[1]) <= _TIMEOUT_STREAK_TTL_SECONDS:
                streak = prev[0] + 1
            else:
                streak = 1
            if streak >= 2:
                _TIMEOUT_STREAK.pop(model_key, None)
                _MODEL_COOLDOWN[model_key] = (
                    now + _COOLDOWN_TRANSIENT_SECONDS,
                    "Timeout liên tiếp (45s)",
                )
            else:
                _TIMEOUT_STREAK[model_key] = (streak, now)
        return
    elif "HTTP 429" in err_msg:
        dur = _COOLDOWN_RPM_SECONDS
        reason = "429 giới hạn phút (60s)"
    elif "HTTP 404" in err_msg:
        dur = _COOLDOWN_RPD_SECONDS
        reason = "404 không khả dụng (600s)"
    elif "HTTP 503" in err_msg:
        dur = _COOLDOWN_TRANSIENT_SECONDS
        reason = "503 quá tải (45s)"

    if dur > 0:
        with _STATE_LOCK:
            _MODEL_COOLDOWN[model_key] = (time.monotonic() + dur, reason)


def _cache_get(key: str) -> dict[str, Any] | None:
    with _STATE_LOCK:
        hit = _EXTRACTION_CACHE.get(key)
        if hit is None:
            return None
        _EXTRACTION_CACHE.move_to_end(key)
        return copy.deepcopy(hit)


def _cache_set(key: str, value: dict[str, Any]) -> None:
    with _STATE_LOCK:
        _EXTRACTION_CACHE[key] = copy.deepcopy(value)
        _EXTRACTION_CACHE.move_to_end(key)
        while len(_EXTRACTION_CACHE) > _CACHE_MAX_ITEMS:
            _EXTRACTION_CACHE.popitem(last=False)


# ---- Magic Bytes Validation ----
def _detect_magic_kind(file_bytes: bytes) -> str:
    if file_bytes.startswith(b"%PDF-"):
        return "pdf"
    if file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if file_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
        return "webp"
    head = file_bytes[:2048]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    head = head.lstrip(b" \t\r\n")
    if _XML_HEADER_RE.match(head):
        return "xml"
    return "unknown"


def _detect_and_validate_file(file_bytes: bytes, filename: str) -> tuple[str, str]:
    if not file_bytes:
        raise ValueError("File tải lên bị rỗng.")
    if len(file_bytes) > MAX_FILE_BYTES:
        raise ValueError("Dung lượng file vượt quá giới hạn tối đa 15 MB.")

    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MIME_BY_EXT:
        raise ValueError("Định dạng file không hỗ trợ. Vui lòng chọn .pdf, .png, .jpg, .jpeg, .webp hoặc .xml.")

    expected_kind = "jpeg" if ext in (".jpg", ".jpeg") else ext.lstrip(".")
    actual_kind = _detect_magic_kind(file_bytes)
    if actual_kind == "unknown":
        raise ValueError(
            f'Nội dung tệp "{Path(filename or "").name or "document"}" không đúng chuẩn định dạng {ext}. Vui lòng kiểm tra lại tệp.'
        )
    if actual_kind != expected_kind:
        raise ValueError(
            f"Đuôi tệp ({ext}) không khớp với nội dung thực tế ({actual_kind.upper()}). Từ chối xử lý để đảm bảo an toàn."
        )
    return ext, ALLOWED_MIME_BY_EXT[ext]


# ---- Date, Field Canonicalization & Money Parsing ----
def _normalize_vn_date(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m_vn = re.search(r"ngày\s*(\d{1,2})\s*tháng\s*(\d{1,2})\s*năm\s*(\d{4})", text, re.IGNORECASE)
    if m_vn:
        d, m, y = int(m_vn.group(1)), int(m_vn.group(2)), int(m_vn.group(3))
        try:
            return datetime(y, m, d).strftime("%d/%m/%Y")
        except ValueError:
            return text

    m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s].*)?$", text)
    if m_iso:
        y, m, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            return datetime(y, m, d).strftime("%d/%m/%Y")
        except ValueError:
            return text

    m_dmy = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?:\s+.*)?$", text)
    if m_dmy:
        d, m, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        try:
            return datetime(y, m, d).strftime("%d/%m/%Y")
        except ValueError:
            return text

    return text


def _normalize_field_key(key: str) -> str:
    cleaned = " ".join(str(key or "").strip().split())
    return FIELD_ALIASES.get(cleaned.lower(), cleaned)


def _canonicalize_fields(fields: dict[str, Any], doc_mode: str) -> dict[str, str]:
    if not isinstance(fields, dict):
        fields = {}
    if doc_mode != "invoice":
        return {str(k).strip(): ("" if v is None else str(v).strip()) for k, v in fields.items() if str(k).strip()}

    out: dict[str, str] = {k: "" for k in INVOICE_STANDARD_FIELDS}
    extras: dict[str, str] = {}
    for raw_k, raw_v in fields.items():
        k_str = str(raw_k or "").strip()
        if not k_str:
            continue
        val_str = "" if raw_v is None else str(raw_v).strip()
        canon_k = _normalize_field_key(k_str)
        if canon_k in out:
            if val_str and not out[canon_k]:
                out[canon_k] = val_str
        elif val_str:
            extras[canon_k] = val_str

    if out["Ngày lập"]:
        out["Ngày lập"] = _normalize_vn_date(out["Ngày lập"])
    out.update(extras)
    return out


def build_invoice_key(fields: dict[str, Any]) -> str:
    """Build canonical deduplication key '<MST10>|<KY_HIEU>|<SO_HD>' when all 3 fields are non-empty."""
    canon = _canonicalize_fields(fields or {}, "invoice")
    mst_digits = re.sub(r"\D", "", str(canon.get("MST người bán") or ""))
    mst = mst_digits[:10] if len(mst_digits) >= 10 else mst_digits

    ky_hieu = re.sub(r"\s+", "", str(canon.get("Ký hiệu") or "")).upper()
    if len(ky_hieu) == 7 and ky_hieu[0] in "123456" and ky_hieu[1] in ("C", "K"):
        ky_hieu = ky_hieu[1:]

    so_hd_raw = re.sub(r"\s+", "", str(canon.get("Số hóa đơn") or "")).upper()
    so_hd = (so_hd_raw.lstrip("0") or "0") if so_hd_raw else ""

    if mst and ky_hieu and so_hd:
        return f"{mst}|{ky_hieu}|{so_hd}"
    return ""


def apply_duplicate_invoice_warning(doc: dict[str, Any], dup_row: dict[str, Any] | None) -> None:
    if not dup_row:
        return
    old_id = dup_row.get("id", "")
    old_fname = str(dup_row.get("filename") or "")
    msg = (
        f"Trùng hóa đơn đã lưu trước đó (ID #{old_id}, tệp: {old_fname}) - "
        "kiểm tra tránh tính đôi khi đối chiếu công nợ"
    )
    existing = [str(w) for w in (doc.get("warnings") or []) if str(w).strip() and str(w) != msg]
    doc["warnings"] = [msg, *existing]
    doc["needs_review"] = True


def _canonicalize_items(items: list[Any], doc_mode: str) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if doc_mode != "invoice":
            out.append({str(k).strip(): ("" if v is None else str(v)) for k, v in it.items() if str(k).strip()})
            continue

        row: dict[str, str] = {k: "" for k in ITEM_STANDARD_FIELDS}
        extras: dict[str, str] = {}
        for raw_k, raw_v in it.items():
            k_str = " ".join(str(raw_k or "").strip().split())
            if not k_str:
                continue
            v_str = "" if raw_v is None else str(raw_v)
            canon_k = ITEM_FIELD_ALIASES.get(k_str.lower(), k_str)
            if canon_k in row:
                if v_str.strip() and not row[canon_k].strip():
                    row[canon_k] = v_str
            elif v_str.strip():
                extras[canon_k] = v_str
        row.update(extras)
        out.append(row)
    return out


_PERCENT_COL_RE = re.compile(r"(thuế\s*suất|vat\s*\(%?\)|tỷ\s*lệ|phần\s*trăm|%)", re.IGNORECASE)
_QTY_COL_RE = re.compile(r"^(?:sl|số\s*lượng|so\s*luong|qty|quantity)$", re.IGNORECASE)
_MONEY_COL_RE = re.compile(
    r"(tổng\s*tiền|tổng\s*thanh\s*toán|tiền\s*trước\s*thuế|tiền\s*thuế|đơn\s*giá|thành\s*tiền|thuế\s*vat|thuế\s*gtgt|giá\s*bán|số\s*tiền|chi\s*phí|doanh\s*thu|chiết\s*khấu|giảm\s*giá)",
    re.IGNORECASE,
)


def _is_money_column(header: str) -> bool:
    h = str(header or "")
    if _PERCENT_COL_RE.search(h):
        return False
    return bool(_MONEY_COL_RE.search(h))


def _is_quantity_column(header: str) -> bool:
    return bool(_QTY_COL_RE.match(" ".join(str(header or "").strip().split())))


def _parse_quantity(val: Any) -> int | float | str:
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return val
    raw = str(val or "").strip()
    if not raw:
        return ""
    work = raw.replace("\u2212", "-").replace("\u2013", "-").replace(" ", "")
    neg = False
    if work.startswith("-"):
        neg = True
        work = work[1:]
    elif work.startswith("+"):
        work = work[1:]
    if not work or not re.fullmatch(r"[\d.,]+", work):
        return raw

    parsed: int | float | None = None
    if re.fullmatch(r"\d+", work):
        parsed = int(work)
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", work):
        parsed = int(work.replace(".", ""))
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", work):
        parsed = int(work.replace(",", ""))
    elif re.fullmatch(r"\d+[.,]\d+", work):
        parsed = float(work.replace(",", "."))

    if parsed is None:
        return raw
    if isinstance(parsed, float) and parsed.is_integer():
        parsed = int(parsed)
    return -parsed if neg else parsed


def _parse_vnd_amount(val: Any) -> int | float | str:
    """Convert Vietnamese currency strings (including negative discounts like '-39.250' or '(39.250)') to int/float."""
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return val
    raw = str(val or "").strip()
    if not raw:
        return ""
    if "%" in raw:
        return raw

    neg = False
    work = raw.replace("\u2212", "-").replace("\u2013", "-")
    if work.startswith("(") and work.endswith(")"):
        neg = True
        work = work[1:-1].strip()

    cleaned = re.sub(r"(?:vnđ|vnd|đ|₫|\s+)", "", work, flags=re.IGNORECASE)
    if cleaned.startswith("-"):
        neg = not neg
        cleaned = cleaned[1:]
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:]

    if not cleaned or not re.fullmatch(r"[\d.,]+", cleaned):
        return raw

    parsed: int | float | None = None
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
        parsed = int(cleaned.replace(".", ""))
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
        parsed = int(cleaned.replace(",", ""))
    elif re.fullmatch(r"\d+", cleaned):
        parsed = int(cleaned)
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d{1,4}", cleaned):
        parsed = float(cleaned.replace(".", "").replace(",", "."))
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+\.\d{1,4}", cleaned):
        parsed = float(cleaned.replace(",", ""))
    elif re.fullmatch(r"\d+[.,]\d{1,2}", cleaned):
        parsed = float(cleaned.replace(",", "."))

    if parsed is None:
        return raw
    if isinstance(parsed, float) and parsed.is_integer():
        parsed = int(parsed)
    return -parsed if neg else parsed


def _format_vnd_display(amount: int | float) -> str:
    if isinstance(amount, float) and not amount.is_integer():
        s = f"{amount:,.2f}".rstrip("0").rstrip(".")
        return s.replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{int(round(amount)):,}".replace(",", ".")


# ---- XML E-Invoice Parser (Thong tu 78) ----
def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _find_descendant(node: ET.Element, name: str) -> ET.Element | None:
    target = name.lower()
    for elem in node.iter():
        if elem is not node and _local_tag(elem.tag).lower() == target:
            return elem
    return None


def _find_all_descendants(node: ET.Element, name: str) -> list[ET.Element]:
    target = name.lower()
    return [elem for elem in node.iter() if elem is not node and _local_tag(elem.tag).lower() == target]


def _find_child(node: ET.Element, name: str) -> ET.Element | None:
    target = name.lower()
    for child in node:
        if _local_tag(child.tag).lower() == target:
            return child
    return None


def _child_text(node: ET.Element | None, *names: str) -> str:
    cur = node
    for idx, name in enumerate(names):
        if cur is None:
            return ""
        nxt = _find_child(cur, name)
        if nxt is None and idx == 0:
            nxt = _find_descendant(cur, name)
        cur = nxt
    if cur is None or cur.text is None:
        return ""
    return cur.text.strip()


def _format_xml_number(raw: str, is_money: bool = False) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        val = float(text.replace(",", "."))
    except ValueError:
        return text
    if is_money:
        return _format_vnd_display(val)
    if val.is_integer():
        return str(int(val))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _extract_lookup_code_from_hdon(hdon: ET.Element) -> str:
    mccqt_node = _find_descendant(hdon, "MCCQT")
    if mccqt_node is not None and mccqt_node.text and mccqt_node.text.strip():
        return mccqt_node.text.strip()
    for ttin in _find_all_descendants(hdon, "TTin"):
        ttruong = _child_text(ttin, "TTruong").lower()
        dlieu = _child_text(ttin, "DLieu")
        if dlieu and any(k in ttruong for k in ("tra cứu", "tra cuu", "tracuu", "mã nhận", "reservation", "lookup")):
            return dlieu
    return ""


def _parse_single_hdon(
    hdon: ET.Element,
    filename: str,
    requested_mode: str = "invoice",
) -> dict[str, Any]:
    ndhdon = _find_descendant(hdon, "NDHDon") or hdon
    ttchung = _find_descendant(hdon, "TTChung")
    nban = _find_descendant(ndhdon, "NBan") or _find_descendant(hdon, "NBan")
    nmua = _find_descendant(ndhdon, "NMua")
    ttoan = _find_descendant(ndhdon, "TToan")

    ky_hieu = _child_text(ttchung, "KHHDon") or _child_text(hdon, "KHHDon")
    mau_so = _child_text(ttchung, "KHMSHDon") or _child_text(hdon, "KHMSHDon")
    so_hd = _child_text(ttchung, "SHDon") or _child_text(hdon, "SHDon")
    ngay_lap = _normalize_vn_date(_child_text(ttchung, "NLap") or _child_text(hdon, "NLap"))
    ma_tra_cuu = _extract_lookup_code_from_hdon(hdon)

    don_vi_ban = _child_text(nban, "Ten")
    mst_ban = _child_text(nban, "MST")
    don_vi_mua = _child_text(nmua, "Ten") or _child_text(nmua, "HVTNMHang")
    mst_mua = _child_text(nmua, "MST")

    tien_truoc_thue = _format_xml_number(_child_text(ttoan, "TgTCThue"), is_money=True)
    tien_thue = _format_xml_number(_child_text(ttoan, "TgTThue"), is_money=True)
    tong_thanh_toan = _format_xml_number(_child_text(ttoan, "TgTTTBSo"), is_money=True)

    tax_rates: list[str] = []
    if ttoan is not None:
        for tsuat_el in _find_all_descendants(ttoan, "TSuat"):
            val = (tsuat_el.text or "").strip()
            if val and val not in tax_rates:
                tax_rates.append(val)

    items: list[dict[str, str]] = []
    for hh in _find_all_descendants(ndhdon, "HHDVu"):
        ten_hh = _child_text(hh, "THHDVu")
        dvt = _child_text(hh, "DVTinh")
        sluong = _format_xml_number(_child_text(hh, "SLuong"), is_money=False)
        dgia = _format_xml_number(_child_text(hh, "DGia"), is_money=True)
        thtien_raw = _child_text(hh, "ThTien")
        tchat = _child_text(hh, "TChat")
        thtien = _format_xml_number(thtien_raw, is_money=True)
        if tchat == "3" and thtien and not thtien.startswith("-"):
            thtien = "-" + thtien
        tsuat = _child_text(hh, "TSuat")
        if tsuat and tsuat not in tax_rates:
            tax_rates.append(tsuat)
        if any((ten_hh, dvt, sluong, dgia, thtien, tsuat)):
            items.append(
                {
                    "Tên hàng hóa, dịch vụ": ten_hh,
                    "ĐVT": dvt,
                    "Số lượng": sluong,
                    "Đơn giá": dgia,
                    "Thành tiền": thtien,
                    "Thuế suất (%)": tsuat,
                }
            )

    fields = _canonicalize_fields(
        {
            "Ký hiệu": ky_hieu,
            "Mẫu số": mau_so,
            "Số hóa đơn": so_hd,
            "Ngày lập": ngay_lap,
            "Mã tra cứu": ma_tra_cuu,
            "Đơn vị bán": don_vi_ban,
            "MST người bán": mst_ban,
            "Đơn vị mua": don_vi_mua,
            "MST người mua": mst_mua,
            "Tiền trước thuế": tien_truoc_thue,
            "Thuế suất (%)": ", ".join(tax_rates),
            "Tiền thuế GTGT": tien_thue,
            "Tổng thanh toán": tong_thanh_toan,
        },
        "invoice",
    )

    title_parts = [p for p in (f"Số {so_hd}" if so_hd else "", don_vi_ban) if p]
    title = f"Hóa đơn XML - {' - '.join(title_parts)}" if title_parts else (Path(filename).stem or "Hóa đơn XML")
    summary_bits = []
    if don_vi_ban:
        summary_bits.append(f"Đơn vị bán: {don_vi_ban}")
    if ngay_lap:
        summary_bits.append(f"Ngày {ngay_lap}")
    if tong_thanh_toan:
        summary_bits.append(f"Tổng thanh toán {tong_thanh_toan}đ")
    if items:
        summary_bits.append(f"{len(items)} dòng hàng")
    summary = " - ".join(summary_bits) if summary_bits else "Hóa đơn điện tử XML chuẩn Thông tư 78."

    is_cv_mismatch = requested_mode == "cv"
    eff_mode = "cv" if is_cv_mismatch else "invoice"
    doc_status = "Sai loại tài liệu" if is_cv_mismatch else "Hợp lệ"

    doc: dict[str, Any] = {
        "filename": filename,
        "file_type": "xml",
        "doc_mode": eff_mode,
        "doc_status": doc_status,
        "is_valid_type": not is_cv_mismatch,
        "title": title,
        "summary": summary,
        "fields": fields,
        "items": items,
        "model_used": "xml-parser-tt78",
        "invoice_key": "" if is_cv_mismatch else build_invoice_key(fields),
    }
    warnings, needs_review = _validate_extraction(doc, "invoice", "xml-parser-tt78")
    if is_cv_mismatch:
        mismatch_msg = "Tệp XML là hóa đơn điện tử, không khớp với chế độ CV đang chọn"
        warnings = [mismatch_msg, *[w for w in warnings if w != mismatch_msg]]
        needs_review = True
    doc["warnings"] = warnings
    doc["needs_review"] = needs_review
    return doc


def _parse_vn_einvoice_xml(file_bytes: bytes, filename: str, doc_mode: str = "invoice") -> dict[str, Any]:
    if _XXE_RE.search(file_bytes.decode("latin-1", errors="ignore")):
        raise ValueError("Tệp XML bị từ chối vì chứa khai báo DOCTYPE hoặc ENTITY không an toàn (chống XXE).")
    try:
        text = file_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = file_bytes.decode("utf-8", errors="replace")
    if _XXE_RE.search(text):
        raise ValueError("Tệp XML bị từ chối vì chứa khai báo DOCTYPE hoặc ENTITY không an toàn (chống XXE).")

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"Tệp XML bị lỗi cú pháp, không thể đọc: {exc}") from exc

    if _local_tag(root.tag).lower() == "hdon":
        hdons = [root]
    else:
        hdons = _find_all_descendants(root, "HDon")
    if not hdons:
        raise ValueError("Tệp XML không đúng chuẩn hóa đơn điện tử Thông tư 78 (thiếu thẻ HDon).")

    docs = [_parse_single_hdon(h, filename, requested_mode=doc_mode) for h in hdons]
    return _aggregate_multi_docs(docs)


# ---- JSON Repair & AI REST Calls ----
def _remove_trailing_commas(text: str) -> str:
    """Remove trailing commas before '}' or ']' outside double-quoted JSON strings."""
    out: list[str] = []
    in_string = False
    escaped = False
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in ("}", "]"):
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_truncated_json(raw_text: str) -> str:
    text = (raw_text or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    obj_idx = text.find("{")
    arr_idx = text.find("[")
    starts = [idx for idx in (obj_idx, arr_idx) if idx != -1]
    if not starts:
        return text
    text = text[min(starts) :]

    out: list[str] = []
    stack: list[str] = []
    in_string = False
    escaped = False

    for ch in text:
        out.append(ch)
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]"):
                if stack and stack[-1] == ch:
                    stack.pop()

    if in_string:
        if escaped and out and out[-1] == "\\":
            out.pop()
        out.append('"')

    repaired = "".join(out).rstrip()
    if stack and stack[-1] == "}":
        if re.search(r":\s*$", repaired):
            repaired += ' ""'
        else:
            repaired = re.sub(r',\s*"(?:[^"\\]|\\.)*"\s*$', "", repaired)

    repaired = re.sub(r",\s*$", "", repaired)
    while stack:
        repaired = re.sub(r",\s*$", "", repaired)
        repaired += stack.pop()
    return _remove_trailing_commas(repaired)


def _strip_json_fences(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    obj_idx = text.find("{")
    arr_idx = text.find("[")
    starts = [idx for idx in (obj_idx, arr_idx) if idx != -1]
    if starts:
        min_start = min(starts)
        if min_start > 0:
            text = text[min_start:]

    data: Any = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        cleaned = _remove_trailing_commas(text)
        try:
            data = json.loads(cleaned, strict=False)
        except json.JSONDecodeError:
            try:
                data, _ = json.JSONDecoder(strict=False).raw_decode(cleaned)
            except json.JSONDecodeError:
                repaired = _repair_truncated_json(cleaned)
                data = json.loads(repaired, strict=False)

    if isinstance(data, list):
        data = {"doc_status": "Hợp lệ", "documents": data}
    if not isinstance(data, dict):
        raise ValueError("Phản hồi JSON không phải đối tượng hợp lệ.")
    return data


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float = 35.0,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        full_body = ""
        try:
            full_body = exc.read(65536).decode("utf-8", errors="replace")
        except Exception:
            pass
        redacted_full = _redact_secrets(full_body or str(exc.reason))
        header_ra = exc.headers.get("Retry-After") if exc.headers else None
        retry_after = _extract_retry_delay_seconds(redacted_full, header_ra)
        raise _ApiHttpError(
            exc.code,
            f"HTTP {exc.code}: {redacted_full[:240]}",
            retry_after=retry_after,
            raw_body=redacted_full,
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise _ApiTimeoutError(f"Quá thời gian chờ ({timeout:.0f}s): {_redact_secrets(str(exc))}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)) or "timed out" in str(exc.reason).lower():
            raise _ApiTimeoutError(f"Quá thời gian chờ ({timeout:.0f}s): {_redact_secrets(str(exc.reason))}") from exc
        raise RuntimeError(f"Lỗi kết nối mạng: {_redact_secrets(str(exc.reason))}") from exc


def _call_gemini(
    api_key: str,
    model: str,
    prompt: str,
    b64_data: str,
    mime_type: str,
    timeout: float,
) -> tuple[dict[str, Any], str]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": mime_type, "data": b64_data}},
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    resp = _http_post_json(url, payload, headers, timeout=timeout)
    candidates = resp.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini không trả về nội dung.")
    cand = candidates[0]
    finish_reason = str(cand.get("finishReason") or "").upper()
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
    if not text:
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    return _strip_json_fences(text), finish_reason


def _call_openai_vision(
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    b64_data: str,
    mime_type: str,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> tuple[dict[str, Any], str]:
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if extra_headers:
        headers.update(extra_headers)
    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64_data}"},
                    },
                ],
            }
        ],
    }
    resp = _http_post_json(url, payload, headers, timeout=timeout)
    choices = resp.get("choices") or []
    if not choices:
        raise RuntimeError(f"Model {model} không trả về nội dung.")
    finish_reason = str(choices[0].get("finish_reason") or "").upper()
    content = (choices[0].get("message") or {}).get("content") or ""
    return _strip_json_fences(content), finish_reason


def _compress_image_in_memory(
    image_bytes: bytes,
    max_side: int = 1600,
    quality: int = 82,
) -> tuple[bytes, str]:
    try:
        with Image.open(io.BytesIO(image_bytes)) as img_raw:
            w, h = img_raw.size
            if w <= 0 or h <= 0 or (w * h) > _MAX_IMAGE_PIXELS:
                raise ValueError(
                    f"Ảnh có kích thước quá lớn ({w}x{h} pixel, vượt giới hạn 90 triệu pixel). Vui lòng giảm độ phân giải ảnh."
                )
            if (getattr(img_raw, "format", None) or "").upper() == "JPEG" and hasattr(img_raw, "draft"):
                img_raw.draft("RGB", (max_side, max_side))
            img = ImageOps.exif_transpose(img_raw)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")

            cur_w, cur_h = img.size
            if max(cur_w, cur_h) > max_side:
                if cur_w >= cur_h:
                    new_w = max_side
                    new_h = max(1, round((cur_h * max_side) / cur_w))
                else:
                    new_h = max_side
                    new_w = max(1, round((cur_w * max_side) / cur_h))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except ValueError as exc:
        if "pixel" in str(exc).lower():
            raise
        raise ValueError("Không thể xử lý tệp ảnh (ảnh bị hỏng hoặc định dạng không hợp lệ).") from exc
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise ValueError("Không thể xử lý tệp ảnh (ảnh bị hỏng hoặc vượt giới hạn kích thước an toàn).") from exc


# ---- Mathematical Validation & Warning Layer ----
def _validate_vietnam_mst(mst_raw: str) -> tuple[bool, str]:
    cleaned = re.sub(r"\s+", "", str(mst_raw or "")).strip()
    if not cleaned:
        return True, ""
    m = re.fullmatch(r"(\d{10})(?:-(\d{3}))?", cleaned)
    if not m:
        return False, f'MST "{cleaned}" không đúng định dạng 10 số hoặc 13 số (XXXXXXXXXX-XXX)'
    digits = m.group(1)
    total = sum(int(digits[i]) * _MST_WEIGHTS[i] for i in range(9))
    expected = 10 - (total % 11)
    if expected < 0 or expected > 9 or int(digits[9]) != expected:
        return False, f'MST "{cleaned}" sai chữ số kiểm soát (checksum)'
    return True, ""


def _is_empty_extraction(data: dict[str, Any]) -> bool:
    fields = data.get("fields") or {}
    items = data.get("items") or []
    has_field = any(str(v or "").strip() for v in fields.values())
    has_item = any(
        isinstance(it, dict) and any(str(v or "").strip() for v in it.values())
        for it in items
    )
    return not has_field and not has_item


def _extract_item_amount(item: dict[str, Any]) -> int | float | None:
    if not isinstance(item, dict):
        return None
    for preferred in ("Thành tiền", "Thanh tien", "Tổng tiền", "Giá trị", "Số tiền"):
        for k, v in item.items():
            if str(k).strip().lower() == preferred.lower():
                parsed = _parse_vnd_amount(v)
                if isinstance(parsed, (int, float)):
                    return parsed
    for k, v in item.items():
        if _is_money_column(str(k)) and "đơn giá" not in str(k).lower():
            parsed = _parse_vnd_amount(v)
            if isinstance(parsed, (int, float)):
                return parsed
    return None


def _validate_extraction(
    data: dict[str, Any],
    doc_mode: str,
    model_used: str,
    finish_reason: str = "",
) -> tuple[list[str], bool]:
    warnings: list[str] = []

    if finish_reason in ("MAX_TOKENS", "LENGTH"):
        warnings.append("Phản hồi AI bị cắt ngắn do chạm giới hạn độ dài, vui lòng kiểm tra lại dữ liệu")

    if _is_empty_extraction(data):
        warnings.append("Không trích xuất được dữ liệu từ tài liệu")

    if doc_mode == "invoice" and data.get("doc_status") != "Sai loại tài liệu":
        fields = data.get("fields") or {}
        pre_tax_val = _parse_vnd_amount(fields.get("Tiền trước thuế", ""))
        vat_val = _parse_vnd_amount(fields.get("Tiền thuế GTGT", ""))
        total_val = _parse_vnd_amount(fields.get("Tổng thanh toán", ""))

        pre_tax = float(pre_tax_val) if isinstance(pre_tax_val, (int, float)) else None
        vat = float(vat_val) if isinstance(vat_val, (int, float)) else None
        total = float(total_val) if isinstance(total_val, (int, float)) else None

        if pre_tax is not None and vat is not None and total is not None:
            calc_total = pre_tax + vat
            diff = abs(calc_total - total)
            if diff > 100:
                warnings.append(
                    f"Lệch công thức thuế: Tiền trước thuế ({_format_vnd_display(pre_tax)}) + "
                    f"Tiền thuế GTGT ({_format_vnd_display(vat)}) = {_format_vnd_display(calc_total)} "
                    f"khác Tổng thanh toán ({_format_vnd_display(total)}), lệch {_format_vnd_display(diff)}đ"
                )

        items = data.get("items") or []
        item_amounts = [amt for amt in (_extract_item_amount(it) for it in items) if amt is not None]
        if item_amounts:
            items_sum = sum(float(x) for x in item_amounts)
            targets: list[tuple[str, float]] = []
            if pre_tax is not None:
                targets.append(("Tiền trước thuế", pre_tax))
            if total is not None:
                targets.append(("Tổng thanh toán", total))
            if targets and all(abs(items_sum - t_val) > 100 for _, t_val in targets):
                ref_name, ref_val = targets[0]
                diff_items = abs(items_sum - ref_val)
                warnings.append(
                    f"Lệch tổng dòng hàng: Tổng thành tiền các dòng ({_format_vnd_display(items_sum)}) "
                    f"khác {ref_name} ({_format_vnd_display(ref_val)}), lệch {_format_vnd_display(diff_items)}đ"
                )

        for mst_field in ("MST người bán", "MST người mua"):
            mst_val = str(fields.get(mst_field, "") or "").strip()
            if mst_val:
                ok_mst, mst_msg = _validate_vietnam_mst(mst_val)
                if not ok_mst:
                    warnings.append(f"{mst_field}: {mst_msg}")

        ngay_lap = str(fields.get("Ngày lập", "") or "").strip()
        if ngay_lap:
            try:
                datetime.strptime(ngay_lap, "%d/%m/%Y")
            except ValueError:
                warnings.append(f'Ngày lập "{ngay_lap}" chưa đúng định dạng dd/mm/yyyy hợp lệ')

    is_primary = model_used == "xml-parser-tt78" or model_used.lower().startswith("gemini")
    if not is_primary:
        warnings.append("Trích xuất bằng model dự phòng, vui lòng đối chiếu lại số liệu")

    deduped = list(dict.fromkeys(warnings))
    needs_review = bool(deduped) or (data.get("doc_status") == "Sai loại tài liệu")
    return deduped, needs_review


def _normalize_single_doc(
    raw: dict[str, Any],
    filename: str,
    file_type: str,
    doc_mode: str,
    model_used: str,
    finish_reason: str = "",
) -> dict[str, Any]:
    fields = _canonicalize_fields(raw.get("fields") or {}, doc_mode)
    items = _canonicalize_items(raw.get("items") or [], doc_mode)

    title = str(raw.get("title") or "").strip() or Path(filename).stem
    summary = str(raw.get("summary") or "").strip()
    raw_status = str(raw.get("doc_status") or "").strip().lower()
    doc_status = (
        "Sai loại tài liệu"
        if raw_status in ("sai loại tài liệu", "invalid", "wrong_type", "wrong")
        else "Hợp lệ"
    )
    if doc_mode == "general" and not raw_status:
        doc_status = "Hợp lệ"

    doc: dict[str, Any] = {
        "filename": filename,
        "file_type": file_type,
        "doc_mode": doc_mode,
        "doc_status": doc_status,
        "is_valid_type": doc_status != "Sai loại tài liệu",
        "title": title,
        "summary": summary,
        "fields": fields,
        "items": items,
        "model_used": model_used,
        "invoice_key": build_invoice_key(fields) if doc_mode == "invoice" else "",
    }
    warnings, needs_review = _validate_extraction(doc, doc_mode, model_used, finish_reason=finish_reason)
    doc["warnings"] = warnings
    doc["needs_review"] = needs_review
    return doc


def _aggregate_multi_docs(docs: list[dict[str, Any]]) -> dict[str, Any]:
    if len(docs) == 1:
        return docs[0]
    primary = copy.deepcopy(docs[0])
    primary["documents"] = docs
    primary["needs_review"] = any(bool(d.get("needs_review")) for d in docs)
    agg_warnings: list[str] = []
    for idx, d in enumerate(docs, start=1):
        for w in d.get("warnings") or []:
            w_str = str(w or "").strip()
            if w_str:
                agg_warnings.append(f"[Hóa đơn #{idx}] {w_str}")
    primary["warnings"] = list(dict.fromkeys(agg_warnings))
    return primary


def _normalize_extraction(
    raw: dict[str, Any],
    filename: str,
    file_type: str,
    doc_mode: str,
    model_used: str,
    finish_reason: str = "",
) -> dict[str, Any]:
    docs_raw = raw.get("documents")
    if isinstance(docs_raw, list):
        sub_entries = [d for d in docs_raw if isinstance(d, dict)]
        if sub_entries:
            normalized_docs = [
                _normalize_single_doc(sub, filename, file_type, doc_mode, model_used, finish_reason=finish_reason)
                for sub in sub_entries
            ]
            return _aggregate_multi_docs(normalized_docs)

    return _normalize_single_doc(raw, filename, file_type, doc_mode, model_used, finish_reason=finish_reason)


def unpack_extracted_documents(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Return list of standalone documents when a multi-invoice PDF was split; else [result]."""
    sub_docs = result.get("documents")
    if isinstance(sub_docs, list) and len(sub_docs) > 1:
        out: list[dict[str, Any]] = []
        for idx, sub in enumerate(sub_docs, start=1):
            if isinstance(sub, dict):
                copy_sub = copy.deepcopy(sub)
                copy_sub.pop("documents", None)
                if not copy_sub.get("title"):
                    copy_sub["title"] = f"{Path(result.get('filename', 'document')).stem} #{idx}"
                out.append(copy_sub)
        if out:
            return out
    clean = copy.deepcopy(result)
    clean.pop("documents", None)
    return [clean]


def _is_primary_model(model_used: str) -> bool:
    m = str(model_used or "").strip()
    if not m:
        return False
    if m == "xml-parser-tt78":
        return True
    if m.lower().startswith("gemini"):
        return True
    return m in _get_gemini_models()


def _should_cache_result(result: dict[str, Any], finish_reason: str = "") -> bool:
    if str(finish_reason or "").upper() in ("MAX_TOKENS", "LENGTH"):
        return False
    if result.get("needs_review"):
        return False
    if not _is_primary_model(str(result.get("model_used") or "")):
        return False
    sub_docs = result.get("documents")
    if isinstance(sub_docs, list) and sub_docs:
        return all(not _is_empty_extraction(d) for d in sub_docs if isinstance(d, dict))
    return not _is_empty_extraction(result)


def _call_with_json_retry(
    fn_call: Callable[[float], tuple[dict[str, Any], str]],
    base_timeout: float,
    remaining_budget_fn: Callable[[], float],
) -> tuple[dict[str, Any], str]:
    rem = remaining_budget_fn()
    if rem <= 1.0:
        raise _ApiTimeoutError("Hết ngân sách thời gian 75s.")
    try:
        return fn_call(min(base_timeout, max(1.0, rem)))
    except (ValueError, json.JSONDecodeError) as exc:
        rem_retry = remaining_budget_fn()
        if rem_retry < 8.0:
            raise exc
        return fn_call(min(base_timeout, max(1.0, rem_retry)))


def extract_document(
    file_bytes: bytes,
    filename: str,
    doc_mode: str = "general",
    custom_fields: str = "",
    bypass_cache: bool = False,
) -> dict[str, Any]:
    """
    Extract structured data from XML/PDF/image bytes in memory.
    Never writes uploaded user files to disk and never exposes API keys.
    """
    if doc_mode not in _MODE_PROMPTS:
        raise ValueError("Chế độ trích xuất không hợp lệ (chỉ hỗ trợ invoice, cv, general).")

    ext, mime_type = _detect_and_validate_file(file_bytes, filename)
    custom_clean = (custom_fields or "").strip()
    cache_key = f"{hashlib.sha256(file_bytes).hexdigest()}|{doc_mode}|{custom_clean}"
    if not bypass_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    if ext == ".xml":
        parsed_xml = _parse_vn_einvoice_xml(file_bytes, filename, doc_mode=doc_mode)
        if _should_cache_result(parsed_xml):
            _cache_set(cache_key, parsed_xml)
        return copy.deepcopy(parsed_xml)

    is_pdf = ext == ".pdf"
    if is_pdf and len(file_bytes) > GEMINI_INLINE_PDF_MAX_BYTES:
        raise ValueError(
            "Tệp PDF vượt quá giới hạn gửi trực tiếp của Gemini (~14.5 MB). Vui lòng nén nhỏ hơn rồi thử lại."
        )

    gemini_bytes = file_bytes
    gemini_mime = mime_type
    if not is_pdf and len(file_bytes) > GEMINI_INLINE_IMAGE_MAX_BYTES:
        gemini_bytes, gemini_mime = _compress_image_in_memory(file_bytes, max_side=2048, quality=85)
        if len(gemini_bytes) > GEMINI_INLINE_IMAGE_MAX_BYTES:
            gemini_bytes, gemini_mime = _compress_image_in_memory(gemini_bytes, max_side=1600, quality=76)

    prompt = _MODE_PROMPTS[doc_mode]
    if doc_mode == "general" and custom_clean:
        cols = [c.strip() for c in custom_clean.split(",") if c.strip()]
        cols_list = ", ".join(f'"{c}"' for c in cols) if cols else f'"{custom_clean}"'
        prompt += (
            f"\n\nLƯU Ý QUAN TRỌNG: Người dùng chỉ định các cột/trường ưu tiên cần lấy gồm: {cols_list}.\n"
            f"Hãy ưu tiên bóc tách chính xác các cột này làm key trong từng phần tử của mảng `items` "
            f"(mỗi dòng là một đối tượng có đúng các key: {cols_list}), đồng thời tóm tắt các thông tin tổng quan vào `fields`."
        )

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    openrouter_vision_model = os.getenv("OPENROUTER_VISION_MODEL", "").strip()

    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS

    def remaining_budget() -> float:
        return deadline - time.monotonic()

    errors: list[str] = []
    fallback_empty_result: dict[str, Any] | None = None
    b64_gemini = base64.b64encode(gemini_bytes).decode("ascii")
    raw_size = len(file_bytes)

    # Tier 1 & Tier 2: Gemini (supports both PDF and Images)
    if gemini_key:
        base_gemini_timeout = float(GEMINI_PDF_TIMEOUT if is_pdf else GEMINI_IMAGE_TIMEOUT)
        for model in _get_gemini_models():
            rem_cd, cd_reason = _cooldown_remaining(model)
            if rem_cd > 0:
                errors.append(f"{model}: đang tạm nghỉ {int(round(rem_cd))}s ({cd_reason})")
                continue
            if remaining_budget() < 5.0:
                errors.append(f"{model}: hết ngân sách thời gian 75s")
                break
            try:
                parsed, finish_reason = _call_with_json_retry(
                    lambda t, m=model: _call_gemini(gemini_key, m, prompt, b64_gemini, gemini_mime, timeout=t),
                    base_gemini_timeout,
                    remaining_budget,
                )
                _reset_timeout_streak(model)
                normalized = _normalize_extraction(
                    parsed, filename, ext.lstrip("."), doc_mode, model, finish_reason=finish_reason
                )
                if _is_empty_extraction(normalized) and normalized.get("doc_status") != "Sai loại tài liệu" and "documents" not in normalized:
                    if fallback_empty_result is None:
                        fallback_empty_result = normalized
                    errors.append(f"{model}: trả về dữ liệu rỗng")
                    continue
                if _should_cache_result(normalized, finish_reason=finish_reason):
                    _cache_set(cache_key, normalized)
                return copy.deepcopy(normalized)
            except Exception as exc:  # noqa: BLE001
                msg = _redact_secrets(str(exc))
                _mark_cooldown_if_needed(model, exc, msg, file_size=raw_size)
                errors.append(f"{model}: {msg}")
    else:
        errors.append("Thiếu GEMINI_API_KEY trong .env")

    # Prepare compressed image for Vision fallback tiers (Images only; skip PDF cleanly)
    if not is_pdf:
        vision_bytes = file_bytes
        vision_mime = mime_type
        vision_ready = True
        if len(file_bytes) > GROQ_IMAGE_COMPRESS_THRESHOLD:
            try:
                vision_bytes, vision_mime = _compress_image_in_memory(file_bytes, max_side=1600, quality=82)
                if len(vision_bytes) > GROQ_IMAGE_MAX_BYTES:
                    vision_bytes, vision_mime = _compress_image_in_memory(vision_bytes, max_side=1280, quality=70)
            except Exception as exc:  # noqa: BLE001
                vision_ready = False
                errors.append(f"Nén ảnh dự phòng: {_redact_secrets(str(exc))}")

        if vision_ready:
            b64_vision = base64.b64encode(vision_bytes).decode("ascii")

            # Tier 3: Groq Vision
            if groq_key:
                model = "meta-llama/llama-4-scout-17b-16e-instruct"
                rem_cd, cd_reason = _cooldown_remaining(model)
                if rem_cd > 0:
                    errors.append(f"Groq: đang tạm nghỉ {int(round(rem_cd))}s ({cd_reason})")
                elif remaining_budget() < 5.0:
                    errors.append("Groq: hết ngân sách thời gian 75s")
                else:
                    try:
                        parsed, finish_reason = _call_with_json_retry(
                            lambda t, m=model: _call_openai_vision(
                                "https://api.groq.com/openai/v1/chat/completions",
                                groq_key,
                                m,
                                prompt,
                                b64_vision,
                                vision_mime,
                                timeout=t,
                            ),
                            float(GROQ_IMAGE_TIMEOUT),
                            remaining_budget,
                        )
                        _reset_timeout_streak(model)
                        normalized = _normalize_extraction(
                            parsed, filename, ext.lstrip("."), doc_mode, model, finish_reason=finish_reason
                        )
                        if _is_empty_extraction(normalized) and normalized.get("doc_status") != "Sai loại tài liệu" and "documents" not in normalized:
                            if fallback_empty_result is None:
                                fallback_empty_result = normalized
                            errors.append("Groq: trả về dữ liệu rỗng")
                        else:
                            return copy.deepcopy(normalized)
                    except Exception as exc:  # noqa: BLE001
                        msg = _redact_secrets(str(exc))
                        _mark_cooldown_if_needed(model, exc, msg, file_size=raw_size)
                        errors.append(f"Groq: {msg}")
            else:
                errors.append("Thiếu GROQ_API_KEY trong .env")

            # Tier 4: OpenRouter Vision (ONLY when explicitly configured with a vision model, never openrouter/free)
            if openrouter_key and openrouter_vision_model and openrouter_vision_model.lower() != "openrouter/free":
                model = openrouter_vision_model
                rem_cd, cd_reason = _cooldown_remaining(model)
                if rem_cd > 0:
                    errors.append(f"OpenRouter: đang tạm nghỉ {int(round(rem_cd))}s ({cd_reason})")
                elif remaining_budget() >= 5.0:
                    try:
                        parsed, finish_reason = _call_with_json_retry(
                            lambda t, m=model: _call_openai_vision(
                                "https://openrouter.ai/api/v1/chat/completions",
                                openrouter_key,
                                m,
                                prompt,
                                b64_vision,
                                vision_mime,
                                extra_headers={"X-Title": "Threads Hunter"},
                                timeout=t,
                            ),
                            float(OPENROUTER_IMAGE_TIMEOUT),
                            remaining_budget,
                        )
                        _reset_timeout_streak(model)
                        normalized = _normalize_extraction(
                            parsed, filename, ext.lstrip("."), doc_mode, model, finish_reason=finish_reason
                        )
                        if not _is_empty_extraction(normalized) or normalized.get("doc_status") == "Sai loại tài liệu" or "documents" in normalized:
                            return copy.deepcopy(normalized)
                        if fallback_empty_result is None:
                            fallback_empty_result = normalized
                        errors.append("OpenRouter: trả về dữ liệu rỗng")
                    except Exception as exc:  # noqa: BLE001
                        msg = _redact_secrets(str(exc))
                        _mark_cooldown_if_needed(model, exc, msg, file_size=raw_size)
                        errors.append(f"OpenRouter: {msg}")

    if fallback_empty_result is not None:
        return copy.deepcopy(fallback_empty_result)

    if is_pdf and not gemini_key:
        raise RuntimeError(
            "File PDF cần GEMINI_API_KEY trong file .env (Groq chỉ hỗ trợ ảnh)."
        )

    reason = " | ".join(errors[:5])
    raise RuntimeError(f"Không thể trích xuất dữ liệu qua các tầng AI. Chi tiết: {reason}")


# ---- Excel (.xlsx) Export ----
_HEADER_FILL = PatternFill("solid", fgColor="18181B")
_HEADER_FONT = Font(bold=True, color="FAFAFA", size=11)
_CELL_ALIGN = Alignment(vertical="top", wrap_text=True)
_THIN_BORDER = Border(
    left=Side(style="thin", color="D4D4D8"),
    right=Side(style="thin", color="D4D4D8"),
    top=Side(style="thin", color="D4D4D8"),
    bottom=Side(style="thin", color="D4D4D8"),
)

_VALID_FILL = PatternFill("solid", fgColor="DCFCE7")
_VALID_FONT = Font(bold=True, color="166534", size=11)
_REVIEW_FILL = PatternFill("solid", fgColor="FEF3C7")
_REVIEW_FONT = Font(bold=True, color="92400E", size=11)
_INVALID_FILL = PatternFill("solid", fgColor="FEE2E2")
_INVALID_FONT = Font(bold=True, color="991B1B", size=11)

_VND_FORMAT = '#,##0"đ";-#,##0"đ";0"đ"'


def _sanitize_excel_value(val: Any) -> Any:
    """Strip openpyxl illegal control characters without mutating '+', '-', '@' text."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float)):
        return val
    return ILLEGAL_CHARACTERS_RE.sub("", str(val))


def _excel_cell_val(val: Any, is_money: bool = False, is_qty: bool = False) -> Any:
    if is_money:
        parsed = _parse_vnd_amount(val)
    elif is_qty:
        parsed = _parse_quantity(val)
    else:
        parsed = val
    return _sanitize_excel_value(parsed)


def _append_safe_row(ws: Any, vals: list[Any]) -> int:
    clean_vals = [_sanitize_excel_value(v) for v in vals]
    ws.append(clean_vals)
    row_idx = ws.max_row
    for col_idx, val in enumerate(clean_vals, start=1):
        if isinstance(val, str) and val.startswith("="):
            ws.cell(row=row_idx, column=col_idx).data_type = "s"
    return row_idx


def _effective_excel_status(doc: dict[str, Any]) -> str:
    if doc.get("doc_status") == "Sai loại tài liệu":
        return "Sai loại tài liệu"
    if doc.get("needs_review") or doc.get("warnings"):
        return "Cần xem lại"
    return "Hợp lệ"


def _apply_money_format(ws: Any, money_col_indices: set[int]) -> None:
    if not money_col_indices:
        return
    for row in ws.iter_rows(min_row=2):
        for col_idx in money_col_indices:
            if col_idx <= len(row):
                cell = row[col_idx - 1]
                if isinstance(cell.value, (int, float)):
                    cell.number_format = _VND_FORMAT


def _style_status_cell(cell: Any, text: str) -> None:
    if text == "Sai loại tài liệu":
        cell.fill = _INVALID_FILL
        cell.font = _INVALID_FONT
    elif text == "Cần xem lại":
        cell.fill = _REVIEW_FILL
        cell.font = _REVIEW_FONT
    elif text == "Hợp lệ":
        cell.fill = _VALID_FILL
        cell.font = _VALID_FONT


def _style_sheet(ws: Any, status_col_idx: int | None = None, status_row_idx: int | None = None) -> None:
    for cell in ws[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = _THIN_BORDER
    ws.row_dimensions[1].height = 24

    for r_idx, row in enumerate(ws.iter_rows(min_row=2), start=2):
        for c_idx, cell in enumerate(row, start=1):
            cell.alignment = _CELL_ALIGN
            cell.border = _THIN_BORDER
            txt = str(cell.value or "").strip()
            if (status_col_idx is not None and c_idx == status_col_idx) or (
                status_row_idx is not None and r_idx == status_row_idx and c_idx == 2
            ):
                _style_status_cell(cell, txt)
            elif txt == "Sai loại tài liệu":
                _style_status_cell(cell, txt)

    for col_idx, col in enumerate(ws.columns, 1):
        max_len = 0
        for cell in col:
            val = str(cell.value or "")
            longest_line = max((len(line) for line in val.splitlines()), default=0)
            max_len = max(max_len, longest_line)
        ws.column_dimensions[get_column_letter(col_idx)].width = max(14, min(55, max_len + 4))


def export_document_xlsx(doc: dict[str, Any]) -> bytes:
    """Export a single extracted document to a styled 2-sheet Excel workbook in memory."""
    wb = Workbook()
    doc_mode = str(doc.get("doc_mode") or "general")

    ws_overview = wb.active
    ws_overview.title = "Tổng quan"
    _append_safe_row(ws_overview, ["Trường thông tin", "Giá trị"])
    _append_safe_row(ws_overview, ["Tiêu đề", doc.get("title", "")])
    status_label = _effective_excel_status(doc)
    status_row_idx = _append_safe_row(ws_overview, ["Trạng thái", status_label])
    warnings_text = "; ".join(str(w) for w in (doc.get("warnings") or []) if str(w).strip())
    _append_safe_row(ws_overview, ["Cảnh báo", warnings_text or "-"])
    _append_safe_row(ws_overview, ["File gốc", doc.get("filename", "")])
    _append_safe_row(ws_overview, ["Chế độ", _EXCEL_MODE_LABELS.get(doc_mode, doc_mode)])
    _append_safe_row(ws_overview, ["Model AI", doc.get("model_used", "")])
    _append_safe_row(ws_overview, ["Thời gian (UTC+7)", doc.get("created_at", "")])
    _append_safe_row(ws_overview, ["Tóm tắt", doc.get("summary", "")])

    fields_norm = _canonicalize_fields(doc.get("fields") or {}, doc_mode)
    meta_title_norm = str(doc.get("title") or "").strip().lower()
    for k, v in fields_norm.items():
        key_str = str(k)
        if key_str.strip().lower() == "tiêu đề":
            if str(v or "").strip().lower() == meta_title_norm:
                continue
            key_str = "Tiêu đề tài liệu"
        val_out = _excel_cell_val(v, is_money=_is_money_column(key_str), is_qty=_is_quantity_column(key_str))
        r_idx = _append_safe_row(ws_overview, [key_str, val_out])
        if isinstance(val_out, (int, float)):
            ws_overview.cell(row=r_idx, column=2).number_format = _VND_FORMAT
    _style_sheet(ws_overview, status_row_idx=status_row_idx)

    ws_items = wb.create_sheet(title="Chi tiết")
    items = _canonicalize_items(doc.get("items") or [], doc_mode)
    if items:
        headers: list[str] = list(ITEM_STANDARD_FIELDS) if doc_mode == "invoice" else []
        for it in items:
            for k in it.keys():
                ks = str(k)
                if ks not in headers:
                    headers.append(ks)
        money_cols = {idx for idx, h in enumerate(headers, 1) if _is_money_column(h)}
        qty_cols = {idx for idx, h in enumerate(headers, 1) if _is_quantity_column(h)}
        _append_safe_row(ws_items, headers)
        for it in items:
            row_vals = [
                _excel_cell_val(it.get(h, ""), is_money=(idx in money_cols), is_qty=(idx in qty_cols))
                for idx, h in enumerate(headers, 1)
            ]
            _append_safe_row(ws_items, row_vals)
        _apply_money_format(ws_items, money_cols)
    else:
        _append_safe_row(ws_items, ["Thông báo"])
        _append_safe_row(ws_items, ["Không có dòng chi tiết nào được trích xuất."])
    _style_sheet(ws_items)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_items_sheet(ws: Any, docs: list[dict[str, Any]], *, is_invoice_sheet: bool) -> None:
    canon_items_per_doc = [
        _canonicalize_items(d.get("items") or [], "invoice" if is_invoice_sheet else str(d.get("doc_mode") or "general"))
        for d in docs
    ]
    all_item_keys: list[str] = list(ITEM_STANDARD_FIELDS) if is_invoice_sheet else []
    for it_list in canon_items_per_doc:
        for it in it_list:
            for k in it.keys():
                ks = str(k)
                if ks not in all_item_keys:
                    all_item_keys.append(ks)

    if not all_item_keys or not any(canon_items_per_doc):
        _append_safe_row(ws, ["Thông báo"])
        _append_safe_row(ws, ["Chưa có dữ liệu chi tiết nào."])
        _style_sheet(ws)
        return

    item_headers = ["ID Tài liệu", "Tiêu đề tài liệu", *all_item_keys]
    item_money_cols = {idx for idx, h in enumerate(item_headers, 1) if _is_money_column(h)}
    item_qty_cols = {idx for idx, h in enumerate(item_headers, 1) if _is_quantity_column(h)}
    _append_safe_row(ws, item_headers)
    for d, it_list in zip(docs, canon_items_per_doc):
        for it in it_list:
            vals = [
                _excel_cell_val(it.get(k, ""), is_money=(idx in item_money_cols), is_qty=(idx in item_qty_cols))
                for idx, k in enumerate(all_item_keys, 3)
            ]
            _append_safe_row(ws, [d.get("id", ""), d.get("title", ""), *vals])
    _apply_money_format(ws, item_money_cols)
    _style_sheet(ws)


def export_all_documents_xlsx(docs: list[dict[str, Any]]) -> bytes:
    """Export extraction history into Tổng quan + Chi tiết hóa đơn (+ Chi tiết tài liệu khác if needed)."""
    wb = Workbook()

    ws_overview = wb.active
    ws_overview.title = "Tổng quan"

    norm_fields_per_doc: list[dict[str, str]] = [
        _canonicalize_fields(d.get("fields") or {}, d.get("doc_mode", "general")) for d in docs
    ]
    all_field_keys: list[str] = []
    if any(d.get("doc_mode") == "invoice" for d in docs):
        all_field_keys.extend(INVOICE_STANDARD_FIELDS)
    for fdict in norm_fields_per_doc:
        for ks in fdict.keys():
            if ks not in all_field_keys:
                all_field_keys.append(ks)

    base_headers = [
        "ID",
        "Tiêu đề",
        "Trạng thái",
        "Cảnh báo",
        "File gốc",
        "Chế độ",
        "Model AI",
        "Thời gian (UTC+7)",
        "Tóm tắt",
    ]
    overview_headers = [*base_headers, *all_field_keys]
    overview_money_cols = {idx for idx, h in enumerate(overview_headers, 1) if _is_money_column(h)}

    _append_safe_row(ws_overview, overview_headers)
    for d, fields in zip(docs, norm_fields_per_doc):
        doc_mode = str(d.get("doc_mode") or "general")
        field_vals = [
            _excel_cell_val(fields.get(fk, ""), is_money=(offset in overview_money_cols))
            for offset, fk in enumerate(all_field_keys, len(base_headers) + 1)
        ]
        warnings_str = "; ".join(str(w) for w in (d.get("warnings") or []) if str(w).strip())
        _append_safe_row(
            ws_overview,
            [
                d.get("id", ""),
                d.get("title", ""),
                _effective_excel_status(d),
                warnings_str or "-",
                d.get("filename", ""),
                _EXCEL_MODE_LABELS.get(doc_mode, doc_mode),
                d.get("model_used", ""),
                d.get("created_at", ""),
                d.get("summary", ""),
                *field_vals,
            ],
        )
    _apply_money_format(ws_overview, overview_money_cols)
    _style_sheet(ws_overview, status_col_idx=3)

    invoice_docs = [d for d in docs if d.get("doc_mode") == "invoice"]
    other_docs_with_items = [
        d
        for d in docs
        if d.get("doc_mode") != "invoice"
        and bool(_canonicalize_items(d.get("items") or [], str(d.get("doc_mode") or "general")))
    ]

    if invoice_docs:
        ws_inv_items = wb.create_sheet(title="Chi tiết hóa đơn")
        _write_items_sheet(ws_inv_items, invoice_docs, is_invoice_sheet=True)

    if other_docs_with_items:
        ws_other_items = wb.create_sheet(title="Chi tiết tài liệu khác")
        _write_items_sheet(ws_other_items, other_docs_with_items, is_invoice_sheet=False)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
