"""CEO AI: điều phối tuần tự các module sẵn có qua Native Function Calling REST API.

Quy tắc bảo mật & an toàn:
- Chỉ dùng REST API thuần qua `requests` (Gemini -> Groq), không cài thêm gói hay CrewAI.
- Tuyệt đối không đọc/in/sửa `.env`; mọi thông báo lỗi đi qua `_redact_secrets()`.
- Tuyệt đối không khai báo hay thực thi bất kỳ hàm xóa dữ liệu (DELETE/clear/unlink) nào.
- Tệp PDF/ảnh đính kèm chỉ xử lý trên RAM, không lưu ra ổ đĩa.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import requests
from dotenv import load_dotenv

from core.browser import open_browser
from core.notifier import TelegramNotifier
from core.storage import Storage
from core.video_maker import PERSONAS, THEMES, normalize_theme, resolve_persona
from platforms.document_ai import (
    MODE_LABELS,
    apply_duplicate_invoice_warning,
    build_invoice_key,
    extract_document,
    unpack_extracted_documents,
)
from platforms.threads import ThreadsHunter, clean_post_content
from platforms.tiktok import TikTokBlockedError, TikTokHunter
from platforms.video_studio import create_video, parse_storyboard, revise_video
from platforms.web_auditor import VisualReviewError, audit_website, run_visual_review

MAX_STEPS = 5
MAX_TOOL_CALLS_PER_TURN = 4
MAX_TOTAL_TOOL_CALLS = 10
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_ATTACHMENT_FILES = 10
MAX_TOTAL_ATTACHMENT_BYTES = 50 * 1024 * 1024  # 50 MB
ALLOWED_ATTACHMENT_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xml"}

_GEMINI_MODELS = ("gemini-4-hydrogen", "gemini-3.6-flash")
_GROQ_MODEL = "openai/gpt-oss-120b"
_GROQ_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
_GEMINI_TIMEOUT: tuple[int, int] = (10, 60)
_GROQ_TIMEOUT: tuple[int, int] = (10, 60)
_MODEL_COOLDOWN_SECONDS = 60.0
_MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
_DOTENV_LOADED = False

_FORBIDDEN_NAME_RE = re.compile(
    r"(delete|clear|remove|drop|unlink|purge|destroy)", re.IGNORECASE
)
_TELEGRAM_INTENT_RE = re.compile(
    r"\b(?:telegram|tele)\b|(?:nhắn|nhan|gửi|gui|bắn|ban)\s+(?:sang\s+|qua\s+)?(?:bot|tele)\b",
    re.IGNORECASE,
)

_SECRET_ENV_NAMES = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "SESSION_SECRET",
    "DASHBOARD_PIN",
)


class CeoApiError(RuntimeError):
    """Lỗi gọi REST API kèm phân loại để fallback và ẩn chi tiết kỹ thuật."""

    def __init__(self, message: str, *, kind: str = "other", status_code: int = 0) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


class CeoUserError(RuntimeError):
    """Thông báo lỗi tiếng Việt gọn gàng, an toàn để hiển thị thẳng trong khung chat."""


def _redact_secrets(text: str) -> str:
    """Loại bỏ API key, token, cookie hoặc PIN khỏi mọi chuỗi trả về/log."""
    cleaned = str(text or "")
    cleaned = re.sub(r"([?&]key=)[^&\s]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(x-goog-api-key['\"]?\s*:\s*['\"]?)[^\s,'\"}\]]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[REDACTED]", cleaned)
    cleaned = re.sub(r"gsk_[0-9A-Za-z_\-]{20,}", "[REDACTED]", cleaned)
    cleaned = re.sub(r"(bot)[0-9]{5,}:[A-Za-z0-9_\-]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(r"(th_session=)[^;\s]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    for env_name in _SECRET_ENV_NAMES:
        val = os.getenv(env_name, "").strip()
        if val and len(val) > 4:
            cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned


def _log_ceo_error(context: str, detail: Any) -> None:
    """In chi tiết lỗi đã che bí mật ra Terminal an toàn với mọi encoding (kể cả cp1252)."""
    line = f"[CEO AI] {context}: {_redact_secrets(str(detail))}"
    try:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        safe_line = line.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe_line, flush=True)
    except Exception:
        try:
            ascii_line = line.encode("ascii", errors="replace").decode("ascii")
            print(ascii_line, flush=True)
        except Exception:
            pass


def _safe_step_update(
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None,
    current_step: str,
    steps_log: list[dict[str, Any]],
) -> None:
    if not on_step_update:
        return
    try:
        on_step_update(current_step, list(steps_log))
    except Exception as exc:  # noqa: BLE001
        _log_ceo_error("on_step_update callback", exc)


def _classify_error(exc: Exception | None) -> str:
    if exc is None:
        return "other"
    if isinstance(exc, CeoApiError):
        if exc.kind == "timeout":
            return "timeout"
        if exc.kind == "connection":
            return "connection"
        if exc.kind == "http":
            if exc.status_code == 429:
                return "rate_limit"
            if exc.status_code >= 500:
                return "server"
    msg = str(exc).lower()
    if "read timed out" in msg or "connect timed out" in msg or "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "429" in msg or "rate limit" in msg or "quota" in msg or "resource_exhausted" in msg:
        return "rate_limit"
    if "httpsconnectionpool" in msg or "connection" in msg or "max retries exceeded" in msg:
        return "connection"
    if "http 5" in msg or "500" in msg or "502" in msg or "503" in msg or "504" in msg:
        return "server"
    return "other"


def _mark_model_cooldown(model_name: str, exc: Exception) -> None:
    if _classify_error(exc) == "rate_limit":
        _MODEL_COOLDOWN_UNTIL[model_name] = time.time() + _MODEL_COOLDOWN_SECONDS


def _order_chain_with_cooldown(chain: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if not chain:
        return []
    now = time.time()
    ready: list[tuple[str, str]] = []
    cooling: list[tuple[float, int, tuple[str, str]]] = []
    for idx, item in enumerate(chain):
        model_name = item[1]
        until = _MODEL_COOLDOWN_UNTIL.get(model_name, 0.0)
        if until <= now:
            _MODEL_COOLDOWN_UNTIL.pop(model_name, None)
            ready.append(item)
        else:
            cooling.append((until, idx, item))
    if ready:
        return ready
    cooling.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in cooling]


def format_friendly_ceo_error(
    exc: Exception | None = None,
    *,
    had_tools: bool = False,
    error_kinds: list[str] | None = None,
) -> str:
    """Chuyển lỗi kỹ thuật thành thông báo tiếng Việt thân thiện cho người dùng."""
    kinds: list[str] = list(error_kinds or [])
    if exc is not None:
        kinds.append(_classify_error(exc))

    if had_tools:
        if "timeout" in kinds:
            return "Đã chạy xong các bước trên, nhưng máy chủ AI phản hồi quá thời gian chờ. Bạn thử gửi lại sau ít giây nhé."
        if "rate_limit" in kinds:
            return "Đã chạy xong các bước trên, nhưng máy chủ AI đang tạm quá tải lượt gọi. Bạn chờ ít giây rồi thử lại nhé."
        return "Đã chạy xong các bước trên, nhưng kết nối tới máy chủ AI bị gián đoạn khi tổng hợp câu trả lời. Bạn xem kết quả các bước bên trên hoặc thử lại sau ít giây nhé."

    if "timeout" in kinds:
        return "Máy chủ AI hiện phản hồi quá thời gian chờ. Bạn thử gửi lại lệnh sau ít giây nhé."
    if "rate_limit" in kinds:
        return "Máy chủ AI đang tạm quá tải lượt gọi. Bạn chờ ít giây rồi thử gửi lại nhé."
    return "Không thể kết nối tới máy chủ AI lúc này. Bạn thử gửi lại sau ít giây nhé."


@dataclass
class WorkerLocks:
    """Adapter lock non-blocking truyền từ app.py để tránh xung đột với các tab khác."""

    try_acquire: Callable[[str], tuple[bool, str]]
    release: Callable[[str], Awaitable[None]]
    is_busy: Callable[[str], bool]
    update_threads_state: Callable[..., None]
    update_tiktok_state: Callable[..., None]


class CeoRuntime:
    """Ngữ cảnh cho một lượt thực thi CEO Bot (chỉ sống trong RAM suốt thời gian job chạy)."""

    def __init__(
        self,
        locks: WorkerLocks,
        attachments: list[tuple[str, bytes]] | None = None,
        on_step_update: Callable[[str, list[dict[str, Any]]], None] | None = None,
        steps_log: list[dict[str, Any]] | None = None,
        allow_telegram: bool = False,
    ) -> None:
        self.locks = locks
        self.attachments: list[tuple[str, bytes]] = list(attachments or [])
        self.artifacts: list[dict[str, Any]] = []
        self._seen_artifacts: set[tuple[str, str]] = set()
        self._on_step_update = on_step_update
        self._steps_log = steps_log if steps_log is not None else []
        self.tool_records: list[dict[str, Any]] = []
        self.allow_telegram: bool = bool(allow_telegram)
        self.attachments_extracted: bool = False
        self._last_extract_summary: dict[str, Any] | None = None

    def add_artifact(self, artifact: dict[str, Any]) -> None:
        kind = str(artifact.get("type") or "")
        ident = str(
            artifact.get("id")
            or artifact.get("batch_id")
            or artifact.get("audit_id")
            or artifact.get("filename")
            or artifact.get("target")
            or artifact.get("content", "")[:40]
        )
        key = (kind, ident)
        if key in self._seen_artifacts:
            return
        self._seen_artifacts.add(key)
        self.artifacts.append(artifact)

    def report_progress(self, text: str) -> None:
        _safe_step_update(self._on_step_update, text, self._steps_log)

    def clear_attachments(self) -> None:
        self.attachments.clear()

    def clear_attachment(self) -> None:
        self.clear_attachments()


# ---------------------------------------------------------------- Tool Schema (Whitelist)
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "get_dashboard_summary",
        "label": "Xem tổng quan số liệu hệ thống",
        "description": (
            "Đọc thống kê tổng quan hiện có trong cơ sở dữ liệu (số bài Threads, video TikTok, "
            "bản kiểm thử QA Web, tài liệu Docs AI, video Studio) và trạng thái bận/rảnh của từng worker."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "get_threads_posts",
        "label": "Đọc danh sách bài Threads đã lưu",
        "description": (
            "Truy vấn các bài viết Threads đã lưu trong database để tóm tắt, lọc viral/nỗi đau, "
            "hoặc lấy nội dung chuẩn bị đẩy sang Video Studio."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["all", "viral", "pain"],
                    "description": "Loại bài: all (tất cả), viral (nhiều tim), pain (nỗi đau/nhu cầu).",
                },
                "search": {
                    "type": "string",
                    "description": "Từ khóa tìm kiếm trong nội dung hoặc @tác giả (tùy chọn).",
                },
                "sort": {
                    "type": "string",
                    "enum": ["latest", "likes"],
                    "description": "Sắp xếp: latest (mới nhất) hoặc likes (nhiều tim nhất).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Số bài tối đa muốn lấy (1 đến 20, mặc định 10).",
                },
            },
        },
    },
    {
        "name": "hunt_threads",
        "label": "Quét trend / săn bài mới trên Threads",
        "description": (
            "Mở trình duyệt chạy ngầm để quét bảng tin hoặc tìm kiếm theo từ khóa trên Threads và lưu bài đạt chuẩn vào database. "
            "LƯU Ý: Luôn để auto_send_telegram=false trừ khi người dùng yêu cầu rõ ràng tự gửi Telegram."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "Từ khóa tìm kiếm trên Threads (để trống nếu muốn quét feed trang chủ).",
                },
                "scrolls": {
                    "type": "integer",
                    "description": "Số lần cuộn trang (1 đến 20, mặc định 5).",
                },
                "min_likes": {
                    "type": "integer",
                    "description": "Ngưỡng số tim tối thiểu để tính là Viral (mặc định 100).",
                },
                "auto_send_telegram": {
                    "type": "boolean",
                    "description": "CHỈ đặt true khi người dùng nói rõ muốn gửi Telegram; mặc định false.",
                },
            },
        },
    },
    {
        "name": "get_tiktok_videos",
        "label": "Đọc danh sách video TikTok đã lưu",
        "description": (
            "Truy vấn các video TikTok đã lưu trong database để tổng hợp trend, phân tích caption/nỗi đau "
            "hoặc chọn nội dung làm video."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["all", "viral", "pain"],
                    "description": "Loại video: all, viral, hoặc pain (nỗi đau/nhu cầu).",
                },
                "search": {
                    "type": "string",
                    "description": "Từ khóa tìm kiếm trong caption hoặc @tác giả.",
                },
                "sort": {
                    "type": "string",
                    "enum": ["newest", "likes"],
                    "description": "Sắp xếp: newest (mới nhất) hoặc likes (nhiều tim nhất).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Số video tối đa muốn lấy (1 đến 20, mặc định 10).",
                },
            },
        },
    },
    {
        "name": "hunt_tiktok",
        "label": "Quét trend / săn video mới trên TikTok",
        "description": (
            "Mở trình duyệt chạy ngầm để quét trang Explore hoặc tìm từ khóa trên TikTok và lưu video mới vào database. "
            "LƯU Ý: Luôn để auto_send_telegram=false trừ khi người dùng yêu cầu rõ ràng gửi Telegram."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "Từ khóa tìm trên TikTok (để trống = quét xu hướng Explore).",
                },
                "scroll_count": {
                    "type": "integer",
                    "description": "Số lần cuộn trang (1 đến 10, mặc định 3).",
                },
                "min_likes": {
                    "type": "integer",
                    "description": "Ngưỡng số tim để đánh dấu Viral (mặc định 1000).",
                },
                "auto_send_telegram": {
                    "type": "boolean",
                    "description": "CHỈ đặt true khi người dùng nói rõ muốn gửi Telegram; mặc định false.",
                },
            },
        },
    },
    {
        "name": "send_item_to_telegram",
        "label": "Gửi bài viết/video sang Telegram",
        "description": (
            "Gửi 1 bài Threads hoặc 1 video TikTok cụ thể (theo row_id trong DB) sang Telegram. "
            "QUY TẮC BẮT BUỘC: CHỈ gọi hàm này khi người dùng YÊU CẦU RÕ RÀNG muốn gửi Telegram."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "enum": ["threads", "tiktok"],
                    "description": "Nền tảng của mục cần gửi: threads hoặc tiktok.",
                },
                "row_id": {
                    "type": "integer",
                    "description": "ID dòng (id số nguyên) trong bảng dữ liệu tương ứng.",
                },
            },
            "required": ["platform", "row_id"],
        },
    },
    {
        "name": "audit_web_url",
        "label": "Kiểm thử QA trang web",
        "description": (
            "Chạy QA Web Auditor bằng Playwright trên cả Desktop (1440x900) và Mobile (390x844) "
            "để chấm Health Score, kiểm tra tràn ngang mobile, link chết, ảnh vỡ, giá trống, lỗi JS/HTTP, SEO. "
            "Có thể bật include_visual_review=true để AI Vision soi thêm UI/UX trên ảnh chụp."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL trang web công khai cần kiểm thử (vd https://example.com).",
                },
                "include_visual_review": {
                    "type": "boolean",
                    "description": "True nếu người dùng muốn AI Vision soi thêm thẩm mỹ/bố cục UI/UX.",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "get_recent_audits",
        "label": "Xem lịch sử kiểm thử QA Web",
        "description": "Đọc danh sách các phiên kiểm thử QA Web gần nhất đã lưu trong database.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Số bản ghi tối đa (1 đến 20, mặc định 10).",
                },
            },
        },
    },
    {
        "name": "run_audit_visual_review",
        "label": "Chạy AI Vision soi UI/UX cho bản QA cũ",
        "description": "Phân tích ảnh chụp màn hình Desktop & Mobile của một bản QA đã có sẵn trong database.",
        "parameters": {
            "type": "object",
            "properties": {
                "audit_row_id": {
                    "type": "integer",
                    "description": "ID dòng (id số nguyên) của bản ghi kiểm thử QA.",
                },
                "force": {
                    "type": "boolean",
                    "description": "True nếu muốn phân tích lại ngay cả khi đã có kết quả trước đó.",
                },
            },
            "required": ["audit_row_id"],
        },
    },
    {
        "name": "extract_attached_document",
        "label": "Bóc tách tài liệu đính kèm (Docs AI)",
        "description": (
            "Trích xuất dữ liệu có cấu trúc tuần tự cho TẤT CẢ các tệp PDF, ảnh hoặc XML hóa đơn điện tử (1 đến 10 tệp) "
            "mà người dùng vừa đính kèm trong tin nhắn này (xử lý hoàn toàn trên RAM, tự lưu từng kết quả vào Docs AI, "
            "tách nhiều hóa đơn trong cùng 1 PDF nếu có, và tạo link tải Excel .xlsx riêng từng tệp lẫn gộp batch)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "doc_mode": {
                    "type": "string",
                    "enum": ["invoice", "cv", "general"],
                    "description": "Chế độ trích xuất: invoice (hóa đơn/biên lai), cv (hồ sơ ứng viên), general (tài liệu chung).",
                },
                "custom_fields": {
                    "type": "string",
                    "description": "Danh sách cột ưu tiên cách nhau dấu phẩy (chỉ dùng khi doc_mode='general').",
                },
            },
        },
    },
    {
        "name": "get_recent_documents",
        "label": "Xem lịch sử tài liệu Docs AI",
        "description": "Đọc các tài liệu đã được trích xuất gần đây trong Docs AI kèm link tải Excel (.xlsx).",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Số tài liệu tối đa (1 đến 20, mặc định 10).",
                },
            },
        },
    },
    {
        "name": "prepare_video_studio_draft",
        "label": "Chuẩn bị bản nháp đẩy sang Video Studio",
        "description": (
            "Soạn sẵn nội dung/kịch bản ý tưởng, giọng đọc và phong cách để người dùng bấm mở thẳng trong tab Video Studio "
            "(chưa render MP4 ngay). Dùng hàm này khi người dùng nói 'đẩy sang Video Studio', 'soạn nháp video', "
            "'chuẩn bị nội dung làm video'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Nội dung chi tiết / ý tưởng / bài viết đã tổng hợp để đưa vào ô nhập Video Studio.",
                },
                "voice": {
                    "type": "string",
                    "enum": list(PERSONAS.keys()),
                    "description": "Giọng đọc gợi ý (mặc định nu_ke_chuyen).",
                },
                "theme": {
                    "type": "string",
                    "enum": list(THEMES),
                    "description": "Phong cách hiển thị (linear-dark, cyber-neon, apple-light, sunset-glow).",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "create_ai_video",
        "label": "Dựng và render video MP4 (Video Studio)",
        "description": (
            "Gọi Video Studio AI để viết storyboard, tạo giọng đọc TTS và render thành file video MP4 hoàn chỉnh. "
            "CHỈ dùng hàm này khi người dùng yêu cầu rõ ràng tạo/dựng/xuất video hoàn chỉnh ngay."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Nội dung, chủ đề hoặc URL trang web cần dựng video.",
                },
                "use_ai": {
                    "type": "boolean",
                    "description": "True để AI tự đạo diễn storyboard (mặc định true).",
                },
                "voice": {
                    "type": "string",
                    "enum": list(PERSONAS.keys()),
                    "description": "Giọng đọc (mặc định nu_ke_chuyen).",
                },
                "theme": {
                    "type": "string",
                    "enum": list(THEMES),
                    "description": "Phong cách video (mặc định linear-dark).",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "revise_existing_video",
        "label": "Chỉnh sửa & render lại video đã có",
        "description": "Sửa kịch bản storyboard và render lại một video AI Motion đã tạo trước đó theo video_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "video_id": {
                    "type": "integer",
                    "description": "ID của video cần sửa trong lịch sử Video Studio.",
                },
                "instruction": {
                    "type": "string",
                    "description": "Yêu cầu chỉnh sửa (đổi màu, tắt phụ đề, sửa lời thoại, tăng thời lượng...).",
                },
                "voice": {
                    "type": "string",
                    "description": "Giọng đọc mới nếu muốn đổi (để trống nếu giữ nguyên).",
                },
                "theme": {
                    "type": "string",
                    "description": "Phong cách mới nếu muốn đổi (để trống nếu giữ nguyên).",
                },
            },
            "required": ["video_id", "instruction"],
        },
    },
    {
        "name": "list_recent_videos",
        "label": "Xem danh sách video trong Video Studio",
        "description": "Liệt kê các video đã dựng gần đây trong Video Studio kèm ID, tiêu đề, thời lượng và link tải.",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Số video tối đa (1 đến 20, mặc định 10).",
                },
            },
        },
    },
]

TOOL_SPEC_BY_NAME: dict[str, dict[str, Any]] = {spec["name"]: spec for spec in TOOL_SPECS}
ALLOWED_CEO_TOOLS: frozenset[str] = frozenset(TOOL_SPEC_BY_NAME.keys())


def _tool_label(name: str) -> str:
    spec = TOOL_SPEC_BY_NAME.get(name)
    return str(spec["label"]) if spec else name


# ---------------------------------------------------------------- System Prompt
_SYSTEM_PROMPT = """Bạn là "CEO AI" điều phối toàn bộ trung tâm điều khiển Threads Hunter • AI Command Center.

NGUYÊN TẮC VẬN HÀNH BẮT BUỘC:
1. Trả lời bằng tiếng Việt có dấu tự nhiên, súc tích, rõ ràng, chuyên nghiệp.
2. Khi người dùng giao việc liên quan đến dữ liệu hoặc công cụ trong hệ thống, hãy gọi ĐÚNG tool theo từng bước tuần tự (không đoán mò số liệu).
3. TUYỆT ĐỐI KHÔNG XÓA DỮ LIỆU: Bạn không có bất kỳ công cụ xóa/dọn sạch nào. Nếu người dùng yêu cầu xóa bài viết, xóa video, xóa lịch sử QA hoặc xóa tài liệu, hãy từ chối lịch sự và hướng dẫn người dùng tự mở tab tương ứng để bấm nút Xóa / Dọn sạch nhằm bảo toàn dữ liệu.
4. AN TOÀN HÀNH ĐỘNG NGOÀI (TELEGRAM): Chỉ được gọi `send_item_to_telegram` hoặc đặt `auto_send_telegram=true` khi người dùng YÊU CẦU RÕ RÀNG muốn gửi sang Telegram. Tuyệt đối không tự ý gửi kèm.
5. PHÂN BIỆT RÕ Ý ĐỊNH VIDEO STUDIO:
   - Nếu người dùng nói "đẩy sang Video Studio", "soạn nháp", "chuẩn bị nội dung làm video" -> gọi `prepare_video_studio_draft` (nhanh, để người dùng tự kiểm tra/gắn ảnh sản phẩm rồi bấm Tạo).
   - Nếu người dùng nói rõ "tạo video luôn", "dựng video ngay", "render video" -> gọi `create_ai_video`.
   - Nếu người dùng muốn ghép nhiều clip quay sẵn (Auto-Edit Clip) -> giải thích rằng Auto-Edit cần chọn 2-15 file clip video trực tiếp ở tab Video Studio -> chế độ Auto-Edit Clip.
6. KHI CÓ FILE ĐÍNH KÈM: Nếu tin nhắn báo có 1 hoặc nhiều tệp PDF/ảnh/XML đính kèm trên RAM và người dùng muốn bóc tách/đọc/kiểm tra hóa đơn/CV/tài liệu, hãy gọi `extract_attached_document` MỘT LẦN với `doc_mode` phù hợp (`invoice`, `cv`, hoặc `general`) - công cụ sẽ tự động trích xuất tuần tự toàn bộ các tệp đính kèm. Nếu kết quả trả về có `needs_review=true` hoặc danh sách `warnings` không rỗng, BẮT BUỘC nêu rõ trạng thái cần xem lại và liệt kê đầy đủ các cảnh báo đó trong câu trả lời cuối cùng.
7. KHI WORKER BÁO BẬN: Nếu một công cụ trả về `busy: true`, không thử lặp lại vô hạn — hãy báo rõ cho người dùng biết tiến trình ở tab đó đang chạy và đợi hoàn tất.
8. Khi trả lời kết quả cuối cùng, chỉ nêu đúng số liệu, tên mục, điểm số và đường dẫn nhận được từ tool; tuyệt đối không bịa thêm kết quả.
9. ĐỊNH DẠNG TRÌNH BÀY: Ưu tiên trình bày bằng gạch đầu dòng súc tích, dễ đọc; chỉ dùng bảng Markdown ngắn gọn (tối đa 4-5 cột) khi thật sự cần so sánh số liệu nhiều dòng."""


# ---------------------------------------------------------------- Helpers
def _parse_bool(value: Any, default: bool = False) -> bool:
    """Chuyển đổi tham số boolean an toàn (tránh bool('false') == True)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return default
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        return default
    return default


def _message_allows_telegram(message: str) -> bool:
    """Chỉ cho phép gửi Telegram khi tin nhắn gốc của người dùng nhắc tới Telegram/gửi bot."""
    return bool(_TELEGRAM_INTENT_RE.search(str(message or "")))


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _format_tiktok_for_telegram(row: dict[str, Any]) -> dict[str, Any]:
    viral = bool(row.get("is_viral"))
    pain = bool(row.get("is_pain_point"))
    if viral and pain:
        category = "🔥 VIRAL + 💡 NỖI ĐAU"
    elif viral:
        category = "🔥 VIRAL"
    elif pain:
        category = "💡 NỖI ĐAU"
    else:
        category = "🎵 VIDEO"
    extras: list[str] = []
    if row.get("views_text"):
        extras.append(f"👁 {row['views_text']}")
    if row.get("comments_count"):
        extras.append(f"💬 {row['comments_count']:,}")
    return {
        "platform": "tiktok",
        "author": row.get("author") or "unknown",
        "content": row.get("description") or "",
        "url": row.get("video_url") or "",
        "likes": int(row.get("likes") or 0),
        "category": category,
        "matched_keywords": extras,
    }


def _short_text(text: str, limit: int = 240) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------- Tool Implementations
async def _tool_get_dashboard_summary(_args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    with Storage() as storage:
        threads_stats = storage.stats()
        tiktok_stats = storage.tiktok_stats()
        audit_stats = storage.audit_stats()
        doc_stats = storage.document_stats()
        videos_count = len(storage.list_videos(limit=500))
    return {
        "ok": True,
        "threads": threads_stats,
        "tiktok": tiktok_stats,
        "qa_audits": audit_stats,
        "documents": doc_stats,
        "videos_count": videos_count,
        "workers_busy": {
            "threads": ctx.locks.is_busy("threads"),
            "tiktok": ctx.locks.is_busy("tiktok"),
            "audit": ctx.locks.is_busy("audit"),
            "video": ctx.locks.is_busy("video"),
        },
    }


async def _tool_get_threads_posts(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    kind = str(args.get("kind") or "all").strip().lower()
    if kind not in ("all", "viral", "pain"):
        kind = "all"
    search = str(args.get("search") or "").strip()[:200]
    sort = str(args.get("sort") or "latest").strip().lower()
    if sort not in ("latest", "likes"):
        sort = "latest"
    limit = _clamp_int(args.get("limit"), 10, 1, 20)

    with Storage() as storage:
        rows = storage.query_posts(kind=kind, search=search, sort=sort, limit=limit)

    items = []
    for r in rows:
        content = clean_post_content(r.get("content") or "") or (r.get("content") or "")
        items.append(
            {
                "id": r["id"],
                "author": r.get("author") or "unknown",
                "likes": int(r.get("likes") or 0),
                "category": r.get("category") or "",
                "content": _short_text(content, 280),
                "url": r.get("url") or "",
                "sent": bool(r.get("sent")),
            }
        )
    if items:
        ctx.add_artifact({"type": "nav", "target": "threads", "label": "Mở tab Threads"})
    return {"ok": True, "count": len(items), "posts": items}


def _run_threads_hunt_sync(
    keyword: str,
    scrolls: int,
    min_likes: int,
    auto_send: bool,
    locks: WorkerLocks,
) -> dict[str, Any]:
    hunter = ThreadsHunter(viral_threshold=min_likes)
    notifier = TelegramNotifier()
    counters = {"new": 0, "sent": 0}
    sample_posts: list[dict[str, Any]] = []

    locks.update_threads_state(
        is_running=True,
        progress_text="CEO AI đang mở trình duyệt quét Threads...",
        step=0,
        total=scrolls,
        found=0,
        new=0,
        sent=0,
        error=None,
    )

    with Storage() as storage:

        def on_match(post: dict[str, Any]) -> None:
            if not storage.save_post(post):
                return
            counters["new"] += 1
            if len(sample_posts) < 5:
                sample_posts.append(
                    {
                        "author": post.get("author", "unknown"),
                        "likes": int(post.get("likes", 0)),
                        "category": post.get("category", ""),
                        "content": _short_text(post.get("content", ""), 180),
                        "url": post.get("url", ""),
                    }
                )
            if auto_send and notifier.is_configured and notifier.send_post(post):
                storage.mark_sent_by_post_id(post["platform"], post["post_id"])
                counters["sent"] += 1
            locks.update_threads_state(new=counters["new"], sent=counters["sent"])

        def on_progress(step: int, total: int, found: int) -> None:
            locks.update_threads_state(
                step=step,
                total=total,
                found=found,
                progress_text=f"Đang cuộn {step}/{total} • trúng {found} bài • mới {counters['new']}",
            )

        with open_browser(headless=True) as page:
            found_posts = hunter.hunt(
                page,
                scrolls=scrolls,
                on_match=on_match,
                on_progress=on_progress,
                keyword=keyword or None,
            )

    locks.update_threads_state(
        is_running=False,
        progress_text=f"Hoàn tất: {counters['new']} bài mới, {counters['sent']} đã gửi Telegram",
    )
    return {
        "ok": True,
        "keyword": keyword,
        "scrolls": scrolls,
        "total_matched": len(found_posts),
        "new_saved": counters["new"],
        "sent_telegram": counters["sent"],
        "samples": sample_posts,
    }


async def _tool_hunt_threads(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    ok, busy_msg = ctx.locks.try_acquire("threads")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    keyword = str(args.get("keyword") or "").strip()[:200]
    scrolls = _clamp_int(args.get("scrolls"), 5, 1, 20)
    min_likes = _clamp_int(args.get("min_likes"), 100, 1, 1_000_000)
    auto_send = _parse_bool(args.get("auto_send_telegram"), default=False)
    if not ctx.allow_telegram:
        auto_send = False

    try:
        res = await asyncio.to_thread(
            _run_threads_hunt_sync, keyword, scrolls, min_likes, auto_send, ctx.locks
        )
        ctx.add_artifact({"type": "nav", "target": "threads", "label": "Xem kết quả ở tab Threads"})
        return res
    except Exception as exc:  # noqa: BLE001
        err_msg = _redact_secrets(str(exc))
        ctx.locks.update_threads_state(is_running=False, progress_text=f"Lỗi: {err_msg}", error=err_msg)
        return {"ok": False, "message": f"Quét Threads thất bại: {err_msg}"}
    finally:
        await ctx.locks.release("threads")


async def _tool_get_tiktok_videos(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    kind = str(args.get("kind") or "all").strip().lower()
    if kind not in ("all", "viral", "pain"):
        kind = "all"
    search = str(args.get("search") or "").strip()[:200]
    sort = str(args.get("sort") or "newest").strip().lower()
    if sort not in ("newest", "likes"):
        sort = "newest"
    limit = _clamp_int(args.get("limit"), 10, 1, 20)

    with Storage() as storage:
        rows = storage.query_tiktok_videos(kind=kind, search=search, sort=sort, limit=limit)

    items = [
        {
            "id": r["id"],
            "author": r.get("author") or "unknown",
            "likes": int(r.get("likes") or 0),
            "comments_count": int(r.get("comments_count") or 0),
            "views_text": r.get("views_text") or "",
            "is_viral": bool(r.get("is_viral")),
            "is_pain": bool(r.get("is_pain_point")),
            "description": _short_text(r.get("description") or "", 260),
            "video_url": r.get("video_url") or "",
            "sent": bool(r.get("sent_to_telegram")),
        }
        for r in rows
    ]
    if items:
        ctx.add_artifact({"type": "nav", "target": "tiktok", "label": "Mở tab TikTok"})
    return {"ok": True, "count": len(items), "videos": items}


def _run_tiktok_hunt_sync(
    keyword: str,
    scroll_count: int,
    min_likes: int,
    auto_send: bool,
    locks: WorkerLocks,
) -> dict[str, Any]:
    hunter = TikTokHunter(viral_threshold=min_likes)
    notifier = TelegramNotifier()
    counters = {"new": 0, "sent": 0}
    samples: list[dict[str, Any]] = []

    locks.update_tiktok_state(
        is_running=True,
        progress_text="CEO AI đang mở TikTok...",
        step=0,
        total=scroll_count,
        found=0,
        new=0,
        sent=0,
        error=None,
    )

    with Storage() as storage:

        def on_match(video: dict[str, Any]) -> None:
            if not storage.save_tiktok_video(video):
                return
            counters["new"] += 1
            if len(samples) < 5:
                samples.append(
                    {
                        "author": video.get("author", "unknown"),
                        "likes": int(video.get("likes", 0)),
                        "views_text": video.get("views_text", ""),
                        "description": _short_text(video.get("description", ""), 180),
                        "video_url": video.get("video_url", ""),
                    }
                )
            if auto_send and notifier.is_configured and notifier.send_post(_format_tiktok_for_telegram(video)):
                storage.mark_tiktok_sent_by_video_id(video["video_id"])
                counters["sent"] += 1
            locks.update_tiktok_state(new=counters["new"], sent=counters["sent"])

        def on_progress(step: int, total: int, found: int) -> None:
            locks.update_tiktok_state(
                step=step,
                total=total,
                found=found,
                progress_text=f"Đang cuộn {step}/{total} • trúng {found} video • mới {counters['new']}",
            )

        found_videos = hunter.hunt(
            keyword=keyword or None,
            scroll_count=scroll_count,
            headless=True,
            on_match=on_match,
            on_progress=on_progress,
            on_status=lambda t: locks.update_tiktok_state(progress_text=t),
        )

    locks.update_tiktok_state(
        is_running=False,
        progress_text=f"Hoàn tất: {counters['new']} video mới, {counters['sent']} đã gửi Telegram",
    )
    return {
        "ok": True,
        "keyword": keyword,
        "scroll_count": scroll_count,
        "total_matched": len(found_videos),
        "new_saved": counters["new"],
        "sent_telegram": counters["sent"],
        "samples": samples,
    }


async def _tool_hunt_tiktok(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    ok, busy_msg = ctx.locks.try_acquire("tiktok")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    keyword = str(args.get("keyword") or "").strip()[:200]
    scroll_count = _clamp_int(args.get("scroll_count"), 3, 1, 10)
    min_likes = _clamp_int(args.get("min_likes"), 1000, 1, 50_000_000)
    auto_send = _parse_bool(args.get("auto_send_telegram"), default=False)
    if not ctx.allow_telegram:
        auto_send = False

    try:
        res = await asyncio.to_thread(
            _run_tiktok_hunt_sync, keyword, scroll_count, min_likes, auto_send, ctx.locks
        )
        ctx.add_artifact({"type": "nav", "target": "tiktok", "label": "Xem kết quả ở tab TikTok"})
        return res
    except TikTokBlockedError as exc:
        msg = _redact_secrets(str(exc))
        ctx.locks.update_tiktok_state(is_running=False, progress_text=f"Lỗi: {msg}", error=msg)
        return {"ok": False, "captcha": True, "message": msg}
    except Exception as exc:  # noqa: BLE001
        msg = _redact_secrets(str(exc))
        ctx.locks.update_tiktok_state(is_running=False, progress_text=f"Lỗi: {msg}", error=msg)
        return {"ok": False, "message": f"Quét TikTok thất bại: {msg}"}
    finally:
        await ctx.locks.release("tiktok")


def _send_item_to_telegram_sync(platform: str, row_id: int) -> dict[str, Any]:
    notifier = TelegramNotifier()
    if not notifier.is_configured:
        return {"ok": False, "message": "Chưa cấu hình TELEGRAM_BOT_TOKEN / MY_CHAT_ID trong .env."}

    with Storage() as storage:
        if platform == "threads":
            row = storage.get_post(row_id)
            if not row:
                return {"ok": False, "message": f"Không tìm thấy bài Threads ID {row_id}."}
            post = dict(row)
            post["content"] = clean_post_content(row.get("content") or "") or (row.get("content") or "")
            post["matched_keywords"] = [
                k.strip() for k in (row.get("matched_keywords") or "").split(",") if k.strip()
            ]
            if not notifier.send_post(post):
                return {"ok": False, "message": "Gửi Telegram thất bại."}
            storage.mark_sent(row_id)
            return {"ok": True, "platform": "threads", "row_id": row_id, "author": post.get("author", "")}

        if platform == "tiktok":
            row = storage.get_tiktok_video(row_id)
            if not row:
                return {"ok": False, "message": f"Không tìm thấy video TikTok ID {row_id}."}
            if not notifier.send_post(_format_tiktok_for_telegram(row)):
                return {"ok": False, "message": "Gửi Telegram thất bại."}
            storage.mark_tiktok_sent(row_id)
            return {"ok": True, "platform": "tiktok", "row_id": row_id, "author": row.get("author", "")}

    return {"ok": False, "message": "platform chỉ hỗ trợ 'threads' hoặc 'tiktok'."}


async def _tool_send_item_to_telegram(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    if not ctx.allow_telegram:
        return {
            "ok": False,
            "blocked": True,
            "message": "Bị chặn gửi Telegram vì tin nhắn gốc của người dùng không yêu cầu gửi Telegram.",
        }
    platform = str(args.get("platform") or "").strip().lower()
    if platform not in ("threads", "tiktok"):
        return {"ok": False, "message": "platform chỉ hỗ trợ 'threads' hoặc 'tiktok'."}
    try:
        row_id = int(args.get("row_id"))
    except (TypeError, ValueError):
        return {"ok": False, "message": "row_id không hợp lệ."}

    try:
        return await asyncio.to_thread(_send_item_to_telegram_sync, platform, row_id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"Gửi Telegram thất bại: {_redact_secrets(str(exc))}"}


async def _tool_audit_web_url(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    url = str(args.get("url") or "").strip()[:500]
    if not url:
        return {"ok": False, "message": "Thiếu URL cần kiểm thử QA."}
    include_visual = _parse_bool(args.get("include_visual_review"), default=False)

    ok, busy_msg = ctx.locks.try_acquire("audit")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    try:
        result = await asyncio.to_thread(audit_website, url)
        with Storage() as storage:
            row_id = storage.save_audit(result)

        visual_summary = None
        ux_score = None
        visual_error = None
        if include_visual:
            try:
                review = await asyncio.to_thread(
                    run_visual_review, result["audit_id"], result.get("final_url") or result["url"]
                )
                with Storage() as storage:
                    storage.save_visual_review(row_id, review)
                ux_score = review.get("ux_score")
                visual_summary = review.get("summary")
            except VisualReviewError as exc:
                visual_error = _redact_secrets(str(exc))
            except Exception as exc:  # noqa: BLE001
                visual_error = _redact_secrets(str(exc))

        summary = result.get("summary") or {}
        ctx.add_artifact(
            {
                "type": "audit",
                "id": row_id,
                "audit_id": result["audit_id"],
                "url": result.get("final_url") or result["url"],
                "health_score": result.get("health_score", 0),
                "critical_count": summary.get("critical_count", 0),
                "warning_count": summary.get("warning_count", 0),
                "ux_score": ux_score,
            }
        )
        return {
            "ok": True,
            "id": row_id,
            "audit_id": result["audit_id"],
            "final_url": result.get("final_url") or result["url"],
            "http_status": result.get("http_status", 0),
            "load_time_ms": result.get("load_time_ms", 0),
            "health_score": result.get("health_score", 0),
            "mobile_overflow": bool(result.get("mobile_overflow")),
            "mobile_overflow_px": result.get("mobile_overflow_px", 0),
            "critical_titles": [c.get("title", "") for c in (result.get("critical") or [])[:8]],
            "warning_titles": [w.get("title", "") for w in (result.get("warning") or [])[:8]],
            "ux_score": ux_score,
            "visual_summary": visual_summary,
            "visual_error": visual_error,
        }
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"Kiểm thử QA thất bại: {_redact_secrets(str(exc))}"}
    finally:
        await ctx.locks.release("audit")


async def _tool_get_recent_audits(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    limit = _clamp_int(args.get("limit"), 10, 1, 20)
    with Storage() as storage:
        rows = storage.list_audits(limit=limit)
    items = []
    for r in rows:
        ux_score = None
        if r.get("visual_review_json"):
            try:
                vr = json.loads(r["visual_review_json"])
                if isinstance(vr, dict):
                    ux_score = vr.get("ux_score")
            except Exception:
                pass
        items.append(
            {
                "id": r["id"],
                "audit_id": r["audit_id"],
                "url": r.get("final_url") or r["url"],
                "health_score": r.get("health_score", 0),
                "critical_count": r.get("critical_count", 0),
                "warning_count": r.get("warning_count", 0),
                "mobile_overflow": bool(r.get("mobile_overflow")),
                "ux_score": ux_score,
                "created_at": r.get("created_at") or "",
            }
        )
    if items:
        ctx.add_artifact({"type": "nav", "target": "qa", "label": "Mở tab QA Auditor"})
    return {"ok": True, "count": len(items), "audits": items}


async def _tool_run_audit_visual_review(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    try:
        row_id = int(args.get("audit_row_id"))
    except (TypeError, ValueError):
        return {"ok": False, "message": "audit_row_id không hợp lệ."}
    force = _parse_bool(args.get("force"), default=False)

    with Storage() as storage:
        row = storage.get_audit(row_id)
    if not row:
        return {"ok": False, "message": f"Không tìm thấy bản ghi QA ID {row_id}."}

    if not force and row.get("visual_review_json"):
        try:
            cached = json.loads(row["visual_review_json"])
            if isinstance(cached, dict) and cached:
                ctx.add_artifact(
                    {
                        "type": "audit",
                        "id": row["id"],
                        "audit_id": row["audit_id"],
                        "url": row.get("final_url") or row["url"],
                        "health_score": row.get("health_score", 0),
                        "critical_count": row.get("critical_count", 0),
                        "warning_count": row.get("warning_count", 0),
                        "ux_score": cached.get("ux_score"),
                    }
                )
                return {"ok": True, "cached": True, "visual_review": cached}
        except Exception:
            pass

    ok, busy_msg = ctx.locks.try_acquire("audit")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    try:
        review = await asyncio.to_thread(
            run_visual_review, row["audit_id"], row.get("final_url") or row["url"]
        )
        with Storage() as storage:
            storage.save_visual_review(row["id"], review)
        ctx.add_artifact(
            {
                "type": "audit",
                "id": row["id"],
                "audit_id": row["audit_id"],
                "url": row.get("final_url") or row["url"],
                "health_score": row.get("health_score", 0),
                "critical_count": row.get("critical_count", 0),
                "warning_count": row.get("warning_count", 0),
                "ux_score": review.get("ux_score"),
            }
        )
        return {"ok": True, "cached": False, "visual_review": review}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": _redact_secrets(str(exc))}
    finally:
        await ctx.locks.release("audit")


async def _tool_extract_attached_document(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    if ctx.attachments_extracted:
        return {
            "ok": True,
            "already_extracted": True,
            "message": "Các tệp đính kèm trong lượt này đã được trích xuất và lưu trước đó, bỏ qua gọi lặp để tránh lưu trùng.",
            "summary": ctx._last_extract_summary or {},
        }
    if not ctx.attachments:
        return {
            "ok": False,
            "message": "Chưa có tệp PDF, ảnh hoặc XML đính kèm trong tin nhắn này. Hãy chọn tệp bằng nút ghim trước khi gửi.",
        }
    if len(ctx.attachments) > MAX_ATTACHMENT_FILES:
        return {
            "ok": False,
            "message": f"Chỉ cho phép đính kèm tối đa {MAX_ATTACHMENT_FILES} tệp trong một lần gửi.",
        }

    total_bytes = 0
    for fname, fbytes in ctx.attachments:
        clean_name = os.path.basename(str(fname or "attachment"))
        ext = os.path.splitext(clean_name)[1].lower()
        if ext not in ALLOWED_ATTACHMENT_EXTS:
            allowed_str = ", ".join(sorted(ALLOWED_ATTACHMENT_EXTS))
            return {
                "ok": False,
                "message": f"Tệp '{clean_name}' có định dạng '{ext or '(không có)'}' không được hỗ trợ (chỉ nhận {allowed_str}).",
            }
        if not isinstance(fbytes, (bytes, bytearray)) or len(fbytes) == 0:
            return {"ok": False, "message": f"Tệp '{clean_name}' bị rỗng (0 byte) hoặc không hợp lệ."}
        if len(fbytes) > MAX_ATTACHMENT_BYTES:
            max_mb = MAX_ATTACHMENT_BYTES // (1024 * 1024)
            return {"ok": False, "message": f"Tệp '{clean_name}' vượt quá giới hạn tối đa {max_mb} MB."}
        total_bytes += len(fbytes)

    if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
        max_total_mb = MAX_TOTAL_ATTACHMENT_BYTES // (1024 * 1024)
        return {
            "ok": False,
            "message": f"Tổng dung lượng tệp đính kèm vượt quá giới hạn {max_total_mb} MB.",
        }

    doc_mode = str(args.get("doc_mode") or "general").strip().lower()
    if doc_mode not in MODE_LABELS:
        doc_mode = "general"
    custom_fields = str(args.get("custom_fields") or "").strip()[:300]

    total = len(ctx.attachments)
    batch_id = f"ceo_{uuid.uuid4().hex[:10]}" if total > 1 else ""
    batch_name = (
        f"CEO AI - {MODE_LABELS.get(doc_mode, 'Tài liệu')} ({total} tệp)"
        if total > 1
        else ""
    )

    results: list[dict[str, Any]] = []
    saved_ids: list[int] = []
    failed_count = 0

    for idx, (fname, fbytes) in enumerate(ctx.attachments, start=1):
        ctx.report_progress(f"Đang bóc tách tài liệu ({idx}/{total}): {fname}...")
        try:
            raw_result = await asyncio.to_thread(
                extract_document,
                fbytes,
                fname,
                doc_mode,
                custom_fields,
            )
            sub_docs = unpack_extracted_documents(raw_result)
            eff_batch_id = batch_id
            eff_batch_name = batch_name
            if len(sub_docs) > 1 and not eff_batch_id:
                eff_batch_id = f"ceo_{uuid.uuid4().hex[:10]}"
                eff_batch_name = f"CEO AI - {fname} ({len(sub_docs)} hóa đơn)"

            for sub in sub_docs:
                sub["batch_id"] = eff_batch_id
                sub["batch_name"] = eff_batch_name
                with Storage() as storage:
                    inv_key = str(sub.get("invoice_key") or "").strip()
                    if not inv_key and sub.get("doc_mode") == "invoice":
                        inv_key = build_invoice_key(sub.get("fields") or {})
                    sub["invoice_key"] = inv_key
                    if inv_key:
                        apply_duplicate_invoice_warning(sub, storage.find_duplicate_invoice(inv_key))
                    row_id = storage.save_document(sub)

                download_url = f"/api/documents/{row_id}/export.xlsx"
                saved_ids.append(row_id)
                warnings = list(sub.get("warnings") or [])
                needs_review = bool(sub.get("needs_review")) or bool(warnings)
                ctx.add_artifact(
                    {
                        "type": "document",
                        "id": row_id,
                        "filename": sub["filename"],
                        "doc_mode": sub["doc_mode"],
                        "doc_status": sub.get("doc_status", "Hợp lệ"),
                        "needs_review": needs_review,
                        "warnings": warnings,
                        "model_used": sub.get("model_used") or "",
                        "title": sub.get("title") or sub["filename"],
                        "summary": sub.get("summary") or "",
                        "fields": sub.get("fields") or {},
                        "items_count": len(sub.get("items") or []),
                        "download_url": download_url,
                    }
                )
                results.append(
                    {
                        "ok": True,
                        "id": row_id,
                        "filename": sub["filename"],
                        "doc_mode": sub["doc_mode"],
                        "doc_status": sub.get("doc_status", "Hợp lệ"),
                        "needs_review": needs_review,
                        "warnings": warnings,
                        "model_used": sub.get("model_used") or "",
                        "title": sub.get("title") or "",
                        "summary": sub.get("summary") or "",
                        "fields": sub.get("fields") or {},
                        "items": (sub.get("items") or [])[:10],
                        "total_items": len(sub.get("items") or []),
                        "download_url": download_url,
                    }
                )
            if eff_batch_id and not batch_id:
                batch_id = eff_batch_id
                batch_name = eff_batch_name
        except Exception as exc:  # noqa: BLE001
            failed_count += 1
            results.append(
                {
                    "ok": False,
                    "filename": fname,
                    "error": _redact_secrets(str(exc)),
                }
            )

    batch_download_url = ""
    if len(saved_ids) >= 2:
        ids_param = ",".join(str(i) for i in saved_ids)
        batch_download_url = f"/api/documents/export-batch.xlsx?ids={ids_param}"
        ctx.add_artifact(
            {
                "type": "document_batch",
                "batch_id": batch_id,
                "batch_name": batch_name,
                "count": len(saved_ids),
                "total_files": max(total, len(saved_ids)),
                "failed_count": failed_count,
                "doc_ids": saved_ids,
                "download_url": batch_download_url,
            }
        )

    if not saved_ids:
        err_preview = "; ".join(r.get("error", "") for r in results[:3] if r.get("error"))
        return {
            "ok": False,
            "total": total,
            "succeeded": 0,
            "failed": failed_count,
            "results": results,
            "message": f"Không thể trích xuất tệp nào: {err_preview}",
        }

    ctx.attachments_extracted = True
    review_count = sum(1 for r in results if r.get("ok") and r.get("needs_review"))
    ctx._last_extract_summary = {
        "total": total,
        "succeeded": len(saved_ids),
        "failed": failed_count,
        "doc_ids": list(saved_ids),
        "batch_download_url": batch_download_url,
        "titles": [r.get("title") or r.get("filename", "") for r in results if r.get("ok")][:10],
    }
    payload: dict[str, Any] = {
        "ok": True,
        "total": total,
        "succeeded": len(saved_ids),
        "failed": failed_count,
        "needs_review_count": review_count,
        "batch_download_url": batch_download_url,
        "results": results,
    }
    if len(saved_ids) == 1 and results and results[0].get("ok"):
        payload["id"] = results[0]["id"]
        payload["title"] = results[0].get("title") or ""
        payload["filename"] = results[0].get("filename") or ""
        payload["download_url"] = results[0].get("download_url") or ""
        payload["needs_review"] = bool(results[0].get("needs_review"))
        payload["warnings"] = list(results[0].get("warnings") or [])
        payload["model_used"] = results[0].get("model_used") or ""
    return payload


async def _tool_get_recent_documents(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    limit = _clamp_int(args.get("limit"), 10, 1, 20)
    with Storage() as storage:
        rows = storage.list_documents(limit=limit)
    items = []
    for r in rows:
        fields = {}
        try:
            fields = json.loads(r.get("fields_json") or "{}")
        except Exception:
            fields = {}
        warnings: list[str] = []
        if r.get("warnings_json"):
            try:
                parsed_w = json.loads(r["warnings_json"])
                if isinstance(parsed_w, list):
                    warnings = [str(w) for w in parsed_w if str(w).strip()]
            except Exception:
                warnings = []
        needs_review = bool(r.get("needs_review")) or bool(warnings)
        items.append(
            {
                "id": r["id"],
                "filename": r["filename"],
                "doc_mode": r["doc_mode"],
                "doc_status": r.get("doc_status") or "Hợp lệ",
                "needs_review": needs_review,
                "warnings": warnings,
                "model_used": r.get("model_used") or "",
                "title": r.get("title") or r["filename"],
                "summary": _short_text(r.get("summary") or "", 180),
                "fields": fields,
                "download_url": f"/api/documents/{r['id']}/export.xlsx",
            }
        )
    if items:
        ctx.add_artifact({"type": "nav", "target": "docs", "label": "Mở tab Docs AI"})
    return {"ok": True, "count": len(items), "documents": items}


async def _tool_prepare_video_studio_draft(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    content = str(args.get("content") or "").strip()[:3000]
    if not content:
        return {"ok": False, "message": "Nội dung chuẩn bị cho Video Studio không được để trống."}
    voice_key, persona = resolve_persona(str(args.get("voice") or ""))
    theme = normalize_theme(str(args.get("theme") or "")) or "linear-dark"
    ctx.add_artifact(
        {
            "type": "video_draft",
            "content": content,
            "voice": voice_key,
            "voice_label": persona["label"],
            "theme": theme,
        }
    )
    return {
        "ok": True,
        "voice": voice_key,
        "voice_label": persona["label"],
        "theme": theme,
        "content_preview": _short_text(content, 240),
        "message": "Đã tạo nút mở nhanh sang Video Studio với nội dung, giọng đọc và phong cách đã chọn.",
    }


async def _tool_create_ai_video(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    content = str(args.get("content") or "").strip()[:6000]
    if not content:
        return {"ok": False, "message": "Thiếu nội dung để dựng video."}
    use_ai = _parse_bool(args.get("use_ai"), default=True)
    voice_key, _ = resolve_persona(str(args.get("voice") or ""))
    theme = normalize_theme(str(args.get("theme") or "")) or "linear-dark"

    ok, busy_msg = ctx.locks.try_acquire("video")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    try:
        result = await create_video(content, use_ai, voice_key, theme, [])
        with Storage() as storage:
            row_id = storage.save_video(result)

        filename = result["filename"]
        video_url = f"/static/videos/{filename}"
        download_url = f"/api/video/download/{filename}"
        ctx.add_artifact(
            {
                "type": "video",
                "id": row_id,
                "filename": filename,
                "title": result.get("title") or filename,
                "url": video_url,
                "download_url": download_url,
                "duration": result.get("duration") or 0,
                "model_used": result.get("model_used") or "",
            }
        )
        return {
            "ok": True,
            "id": row_id,
            "title": result.get("title") or "",
            "filename": filename,
            "duration": result.get("duration") or 0,
            "model_used": result.get("model_used") or "",
            "slides": result.get("slides") or [],
            "url": video_url,
            "download_url": download_url,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"Dựng video thất bại: {_redact_secrets(str(exc))}"}
    finally:
        await ctx.locks.release("video")


async def _tool_revise_existing_video(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    try:
        video_id = int(args.get("video_id"))
    except (TypeError, ValueError):
        return {"ok": False, "message": "video_id không hợp lệ."}
    instruction = str(args.get("instruction") or "").strip()[:1200]
    if not instruction:
        return {"ok": False, "message": "Thiếu yêu cầu chỉnh sửa video."}

    with Storage() as storage:
        old = storage.get_video(video_id)
    if not old:
        return {"ok": False, "message": f"Không tìm thấy video ID {video_id}."}
    if str(old.get("voice") or "").startswith("auto_edit"):
        return {"ok": False, "message": "Video Auto-Edit Clip không dùng storyboard nên không thể sửa qua AI."}
    old_board = parse_storyboard(old.get("storyboard_json"))
    if not old_board:
        return {"ok": False, "message": "Video này không có storyboard để chỉnh sửa."}

    voice_arg = str(args.get("voice") or old.get("voice") or "").strip()
    theme_arg = str(args.get("theme") or "").strip()

    ok, busy_msg = ctx.locks.try_acquire("video")
    if not ok:
        return {"ok": False, "busy": True, "message": busy_msg}

    try:
        result = await revise_video(old_board, instruction, voice_arg, theme_arg)
        with Storage() as storage:
            row_id = storage.save_video(result)
        filename = result["filename"]
        video_url = f"/static/videos/{filename}"
        download_url = f"/api/video/download/{filename}"
        ctx.add_artifact(
            {
                "type": "video",
                "id": row_id,
                "filename": filename,
                "title": result.get("title") or filename,
                "url": video_url,
                "download_url": download_url,
                "duration": result.get("duration") or 0,
                "model_used": result.get("model_used") or "",
            }
        )
        return {
            "ok": True,
            "id": row_id,
            "title": result.get("title") or "",
            "filename": filename,
            "duration": result.get("duration") or 0,
            "url": video_url,
            "download_url": download_url,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"Sửa video thất bại: {_redact_secrets(str(exc))}"}
    finally:
        await ctx.locks.release("video")


async def _tool_list_recent_videos(args: dict[str, Any], ctx: CeoRuntime) -> dict[str, Any]:
    limit = _clamp_int(args.get("limit"), 10, 1, 20)
    with Storage() as storage:
        rows = storage.list_videos(limit=limit)
    items = [
        {
            "id": r["id"],
            "filename": r["filename"],
            "title": r.get("title") or r["filename"],
            "duration": r.get("duration_sec") or 0,
            "voice": r.get("voice") or "",
            "model_used": r.get("model_used") or "",
            "url": f"/static/videos/{r['filename']}",
            "download_url": f"/api/video/download/{r['filename']}",
        }
        for r in rows
    ]
    if items:
        ctx.add_artifact({"type": "nav", "target": "video", "label": "Mở tab Video Studio"})
    return {"ok": True, "count": len(items), "videos": items}


# Ánh xạ tĩnh 1-1: tuyệt đối không dùng getattr/eval, chặn mọi tên ngoài whitelist.
_TOOL_HANDLERS: dict[str, Callable[[dict[str, Any], CeoRuntime], Awaitable[dict[str, Any]]]] = {
    "get_dashboard_summary": _tool_get_dashboard_summary,
    "get_threads_posts": _tool_get_threads_posts,
    "hunt_threads": _tool_hunt_threads,
    "get_tiktok_videos": _tool_get_tiktok_videos,
    "hunt_tiktok": _tool_hunt_tiktok,
    "send_item_to_telegram": _tool_send_item_to_telegram,
    "audit_web_url": _tool_audit_web_url,
    "get_recent_audits": _tool_get_recent_audits,
    "run_audit_visual_review": _tool_run_audit_visual_review,
    "extract_attached_document": _tool_extract_attached_document,
    "get_recent_documents": _tool_get_recent_documents,
    "prepare_video_studio_draft": _tool_prepare_video_studio_draft,
    "create_ai_video": _tool_create_ai_video,
    "revise_existing_video": _tool_revise_existing_video,
    "list_recent_videos": _tool_list_recent_videos,
}


async def _execute_tool(name: str, args: Any, ctx: CeoRuntime) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if _FORBIDDEN_NAME_RE.search(clean_name) or clean_name not in ALLOWED_CEO_TOOLS:
        return {
            "ok": False,
            "blocked": True,
            "message": f"Thao tác '{clean_name}' không được phép trong CEO AI.",
        }
    handler = _TOOL_HANDLERS.get(clean_name)
    if handler is None:
        return {"ok": False, "message": f"Không tìm thấy handler cho '{clean_name}'."}
    safe_args = args if isinstance(args, dict) else {}
    return await handler(safe_args, ctx)


# ---------------------------------------------------------------- REST Function Calling (Gemini -> Groq)
def _to_gemini_declarations(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decls = []
    for s in specs:
        decls.append(
            {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            }
        )
    return decls


def _to_openai_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            },
        }
        for s in specs
    ]


def _post_rest_sync(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: tuple[int, int] = _GEMINI_TIMEOUT,
) -> dict[str, Any]:
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
        resp.raise_for_status()
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError) as exc:
            snippet = ""
            try:
                snippet = str(resp.text or "")[:160]
            except Exception:
                snippet = ""
            raise CeoApiError(
                f"Phản hồi API không phải JSON hợp lệ: {_redact_secrets(snippet or str(exc))}",
                kind="other",
            ) from exc
        if not isinstance(data, dict):
            raise CeoApiError("Phản hồi API không đúng cấu trúc JSON object.", kind="other")
        return data
    except CeoApiError:
        raise
    except requests.Timeout as exc:
        raise CeoApiError(f"API timeout: {_redact_secrets(str(exc))}", kind="timeout") from exc
    except requests.ConnectionError as exc:
        raise CeoApiError(f"API connection error: {_redact_secrets(str(exc))}", kind="connection") from exc
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.text[:240]
            except Exception:
                detail = ""
        raise CeoApiError(
            f"HTTP {code}: {_redact_secrets(detail or str(exc))}",
            kind="http",
            status_code=code,
        ) from exc
    except requests.RequestException as exc:
        raise CeoApiError(f"Lỗi kết nối API: {_redact_secrets(str(exc))}", kind="other") from exc


def _build_user_prompt_text(message: str, attachments: list[tuple[str, bytes]]) -> str:
    text = (message or "").strip()
    if attachments:
        meta_items = [
            {
                "filename": fname,
                "size_kb": max(1, round(len(fbytes) / 1024)),
            }
            for fname, fbytes in attachments
        ]
        meta_json = json.dumps(meta_items, ensure_ascii=False)
        meta = f"\n\n[Đính kèm sẵn trên RAM cho Docs AI ({len(meta_items)} tệp): {meta_json}]"
        default_msg = (
            f"Hãy trích xuất thông tin từ {len(meta_items)} tệp đính kèm này."
            if len(meta_items) > 1
            else "Hãy trích xuất thông tin từ tệp đính kèm này."
        )
        return (text or default_msg) + meta
    return text


def _build_gemini_contents(history: Any, user_text: str) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    safe_history = history[-10:] if isinstance(history, list) else []
    for item in safe_history:
        if not isinstance(item, dict):
            continue
        role = "model" if item.get("role") == "assistant" else "user"
        txt = str(item.get("text") or "").strip()[:2000]
        if not txt:
            continue
        if contents and contents[-1]["role"] == role:
            prev = contents[-1]["parts"][0]["text"]
            contents[-1]["parts"][0]["text"] = f"{prev}\n\n{txt}"
        else:
            contents.append({"role": role, "parts": [{"text": txt}]})
    if contents and contents[-1]["role"] == "user":
        prev = contents[-1]["parts"][0]["text"]
        contents[-1]["parts"][0]["text"] = f"{prev}\n\n{user_text}" if prev else user_text
    else:
        contents.append({"role": "user", "parts": [{"text": user_text}]})
    return contents


def _build_groq_messages(history: Any, user_text: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
    safe_history = history[-10:] if isinstance(history, list) else []
    for item in safe_history:
        if not isinstance(item, dict):
            continue
        role = "assistant" if item.get("role") == "assistant" else "user"
        txt = str(item.get("text") or "").strip()
        if txt:
            messages.append({"role": role, "content": txt[:2000]})
    messages.append({"role": "user", "content": user_text})
    return messages


def _summarize_tool_result(tool_name: str, res: dict[str, Any]) -> str:
    if not res.get("ok"):
        raw_msg = str(res.get("message") or "Không thành công")
        lower_msg = raw_msg.lower()
        if (
            "httpsconnectionpool" in lower_msg
            or "read timed out" in lower_msg
            or "max retries exceeded" in lower_msg
            or "read timeout" in lower_msg
        ):
            _log_ceo_error(f"tool {tool_name}", raw_msg)
            return "Máy chủ AI phản hồi quá thời gian chờ."
        return _redact_secrets(raw_msg)
    if tool_name == "get_dashboard_summary":
        return (
            f"Threads: {res['threads'].get('total', 0)}, TikTok: {res['tiktok'].get('total', 0)}, "
            f"QA: {res['qa_audits'].get('total', 0)}, Docs: {res['documents'].get('total', 0)}, "
            f"Video: {res.get('videos_count', 0)}"
        )
    if tool_name in ("get_threads_posts", "get_tiktok_videos", "get_recent_audits", "get_recent_documents", "list_recent_videos"):
        return f"Đã đọc {res.get('count', 0)} mục"
    if tool_name == "hunt_threads":
        return f"Trúng {res.get('total_matched', 0)} bài, lưu mới {res.get('new_saved', 0)} bài"
    if tool_name == "hunt_tiktok":
        return f"Trúng {res.get('total_matched', 0)} video, lưu mới {res.get('new_saved', 0)} video"
    if tool_name == "audit_web_url":
        return f"Health {res.get('health_score', 0)}/100 ({res.get('final_url', '')})"
    if tool_name == "extract_attached_document":
        if res.get("already_extracted"):
            return "Đã bóc tách tệp đính kèm trước đó (bỏ qua trùng lặp)"
        total = int(res.get("total") or 1)
        if total > 1:
            failed = int(res.get("failed") or 0)
            base = f"Đã bóc tách {res.get('succeeded', 0)}/{total} tệp"
            return f"{base} ({failed} lỗi)" if failed else base
        return f"Đã bóc tách '{res.get('title') or res.get('filename', '')}'"
    if tool_name in ("create_ai_video", "revise_existing_video"):
        return f"Đã xuất {res.get('filename', '')} ({res.get('duration', 0):.0f}s)"
    if tool_name == "prepare_video_studio_draft":
        return "Đã chuẩn bị bản nháp mở Video Studio"
    if tool_name == "send_item_to_telegram":
        return f"Đã gửi {res.get('platform')} #{res.get('row_id')} sang Telegram"
    return "Hoàn tất"


async def _run_tool_step(
    tool_name: str,
    args: Any,
    ctx: CeoRuntime,
    steps_log: list[dict[str, Any]],
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None,
) -> dict[str, Any]:
    label = _tool_label(tool_name)
    entry: dict[str, Any] = {
        "tool": tool_name,
        "label": label,
        "status": "running",
        "summary": "",
        "elapsed_ms": 0,
    }
    steps_log.append(entry)
    _safe_step_update(on_step_update, f"Đang thực hiện: {label}...", steps_log)

    t0 = time.perf_counter()
    res = await _execute_tool(tool_name, args, ctx)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    entry["elapsed_ms"] = elapsed_ms
    entry["status"] = "done" if res.get("ok") else "error"
    entry["summary"] = _summarize_tool_result(tool_name, res)
    ctx.tool_records.append(
        {
            "tool": tool_name,
            "label": label,
            "ok": bool(res.get("ok")),
            "summary": entry["summary"],
            "result": res,
        }
    )
    _safe_step_update(on_step_update, f"Xong: {label}", steps_log)
    return res


async def _try_gemini_model(
    api_key: str,
    model: str,
    history: list[dict[str, str]],
    user_text: str,
    ctx: CeoRuntime,
    steps_log: list[dict[str, Any]],
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None,
) -> tuple[str, bool]:
    """Chạy vòng lặp Gemini Function Calling. Trả về (reply_text, had_tool_calls)."""
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    tools_payload = [{"functionDeclarations": _to_gemini_declarations(TOOL_SPECS)}]
    contents = _build_gemini_contents(history, user_text)
    had_tools = False
    total_tool_calls = 0

    for _step in range(MAX_STEPS + 1):
        if _step == MAX_STEPS or total_tool_calls >= MAX_TOTAL_TOOL_CALLS:
            if ctx.tool_records:
                _safe_step_update(on_step_update, f"Đang tổng hợp kết quả ({model})...", steps_log)
                synthesis_prompt = _build_synthesis_prompt(user_text, ctx.tool_records)
                reply = await _synthesize_with_gemini(api_key, model, history, synthesis_prompt)
                return reply, had_tools
            break

        payload = {
            "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
            "contents": contents,
            "tools": tools_payload,
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": {"temperature": 0.2},
        }
        body = await asyncio.to_thread(_post_rest_sync, endpoint, headers, payload, _GEMINI_TIMEOUT)
        candidates = body.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"{model} không trả về phản hồi.")

        cand_content = candidates[0].get("content")
        if not isinstance(cand_content, dict):
            raise RuntimeError(f"{model} trả về cấu trúc content không hợp lệ.")
        parts = cand_content.get("parts") or []
        fn_calls = [p for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)]

        if not fn_calls:
            text_reply = "".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
            ).strip()
            if not text_reply:
                text_reply = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            if not text_reply:
                raise RuntimeError(f"{model} trả về nội dung rỗng.")
            return text_reply, had_tools

        # Giữ nguyên vẹn toàn bộ object content gốc của Gemini (bao gồm thoughtSignature/thought nếu có).
        contents.append(cand_content)
        had_tools = True

        allowed_this_turn = min(MAX_TOOL_CALLS_PER_TURN, max(0, MAX_TOTAL_TOOL_CALLS - total_tool_calls))
        response_parts: list[dict[str, Any]] = []
        for idx, fc_part in enumerate(fn_calls):
            fc = fc_part["functionCall"]
            fn_name = str(fc.get("name") or "")
            fn_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
            if idx < allowed_this_turn:
                tool_result = await _run_tool_step(fn_name, fn_args, ctx, steps_log, on_step_update)
                total_tool_calls += 1
            else:
                tool_result = {
                    "ok": False,
                    "skipped": True,
                    "message": "Đã đạt giới hạn số lần gọi công cụ trong lượt/phiên này. Hãy tổng hợp kết quả đã có.",
                }
            response_parts.append(
                {
                    "functionResponse": {
                        "name": fn_name,
                        "response": {"result": tool_result},
                    }
                }
            )
        contents.append({"role": "user", "parts": response_parts})

    if ctx.tool_records:
        _safe_step_update(on_step_update, f"Đang tổng hợp kết quả ({model})...", steps_log)
        synthesis_prompt = _build_synthesis_prompt(user_text, ctx.tool_records)
        reply = await _synthesize_with_gemini(api_key, model, history, synthesis_prompt)
        return reply, had_tools

    return "Đã thực hiện đủ các bước xử lý theo yêu cầu của bạn. Bạn kiểm tra kết quả bên dưới nhé.", had_tools


async def _try_groq_model(
    api_key: str,
    history: list[dict[str, str]],
    user_text: str,
    ctx: CeoRuntime,
    steps_log: list[dict[str, Any]],
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None,
    model: str = _GROQ_MODEL,
) -> tuple[str, bool]:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    tools_payload = _to_openai_tools(TOOL_SPECS)
    messages = _build_groq_messages(history, user_text)
    had_tools = False
    total_tool_calls = 0

    for _step in range(MAX_STEPS + 1):
        if _step == MAX_STEPS or total_tool_calls >= MAX_TOTAL_TOOL_CALLS:
            if ctx.tool_records:
                _safe_step_update(on_step_update, f"Đang tổng hợp kết quả ({model})...", steps_log)
                synthesis_prompt = _build_synthesis_prompt(user_text, ctx.tool_records)
                reply = await _synthesize_with_groq(api_key, history, synthesis_prompt, model=model)
                return reply, had_tools
            break

        payload = {
            "model": model,
            "messages": messages,
            "tools": tools_payload,
            "tool_choice": "auto",
            "temperature": 0.2,
        }
        body = await asyncio.to_thread(_post_rest_sync, _GROQ_URL, headers, payload, _GROQ_TIMEOUT)
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("Groq không trả về phản hồi.")
        msg = choices[0].get("message")
        if not isinstance(msg, dict):
            raise RuntimeError("Groq trả về message không hợp lệ.")
        tool_calls = msg.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            tool_calls = []

        if not tool_calls:
            reply_text = str(msg.get("content") or "").strip()
            if not reply_text:
                raise RuntimeError("Groq trả về nội dung rỗng.")
            return reply_text, had_tools

        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tool_calls,
            }
        )
        had_tools = True

        allowed_this_turn = min(MAX_TOOL_CALLS_PER_TURN, max(0, MAX_TOTAL_TOOL_CALLS - total_tool_calls))
        for idx, tc in enumerate(tool_calls):
            fn_obj = tc.get("function") or {}
            fn_name = str(fn_obj.get("name") or "")
            raw_args = fn_obj.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except Exception:
                parsed_args = {}
            if idx < allowed_this_turn:
                tool_result = await _run_tool_step(fn_name, parsed_args, ctx, steps_log, on_step_update)
                total_tool_calls += 1
            else:
                tool_result = {
                    "ok": False,
                    "skipped": True,
                    "message": "Đã đạt giới hạn số lần gọi công cụ trong lượt/phiên này. Hãy tổng hợp kết quả đã có.",
                }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(tc.get("id") or fn_name),
                    "name": fn_name,
                    "content": json.dumps(tool_result, ensure_ascii=False),
                }
            )

    if ctx.tool_records:
        _safe_step_update(on_step_update, f"Đang tổng hợp kết quả ({model})...", steps_log)
        synthesis_prompt = _build_synthesis_prompt(user_text, ctx.tool_records)
        reply = await _synthesize_with_groq(api_key, history, synthesis_prompt, model=model)
        return reply, had_tools

    return "Đã thực hiện xong chuỗi tác vụ theo yêu cầu của bạn.", had_tools


def _build_synthesis_prompt(user_text: str, tool_records: list[dict[str, Any]]) -> str:
    """Tạo prompt tổng hợp chỉ đọc dữ liệu tool đã chạy, cấm tuyệt đối gọi lại tool."""
    blocks: list[str] = []
    total_chars = 0
    for idx, rec in enumerate(tool_records, start=1):
        try:
            raw_json = json.dumps(rec.get("result") or {}, ensure_ascii=False)
        except Exception:
            raw_json = str(rec.get("summary") or "")
        clean_json = _redact_secrets(raw_json)
        if len(clean_json) > 3500:
            clean_json = clean_json[:3500] + "..."
        block = (
            f"{idx}. {rec.get('label') or rec.get('tool')} ({rec.get('tool')}) - "
            f"{'Thành công' if rec.get('ok') else 'Lỗi'}: {rec.get('summary') or ''}\n"
            f"Dữ liệu kết quả: {clean_json}"
        )
        if total_chars + len(block) > 12000 and blocks:
            break
        blocks.append(block)
        total_chars += len(block)

    tool_section = "\n\n".join(blocks)
    return (
        f"Yêu cầu gốc của người dùng:\n{user_text[:2500]}\n\n"
        f"Kết quả các công cụ ĐÃ THỰC THI XONG:\n{tool_section}\n\n"
        "Các công cụ bên trên ĐÃ ĐƯỢC THỰC THI XONG. Tuyệt đối không yêu cầu chạy lại công cụ. "
        "Hãy dựa hoàn toàn vào dữ liệu kết quả trên để viết câu trả lời tổng hợp tiếng Việt rõ ràng, đầy đủ số liệu cho người dùng."
    )


async def _synthesize_with_gemini(
    api_key: str,
    model: str,
    history: list[dict[str, str]],
    synthesis_prompt: str,
) -> str:
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    payload = {
        "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
        "contents": _build_gemini_contents(history, synthesis_prompt),
        "generationConfig": {"temperature": 0.2},
    }
    body = await asyncio.to_thread(_post_rest_sync, endpoint, headers, payload, _GEMINI_TIMEOUT)
    candidates = body.get("candidates") or []
    if not candidates:
        raise CeoApiError(f"{model} không trả về phản hồi tổng hợp.", kind="other")
    cand_content = candidates[0].get("content")
    if not isinstance(cand_content, dict):
        raise CeoApiError(f"{model} trả về cấu trúc content không hợp lệ.", kind="other")
    parts = cand_content.get("parts") or []
    text_reply = "".join(
        p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
    ).strip()
    if not text_reply:
        text_reply = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    if not text_reply:
        raise CeoApiError(f"{model} trả về nội dung tổng hợp rỗng.", kind="other")
    return text_reply


async def _synthesize_with_groq(
    api_key: str,
    history: list[dict[str, str]],
    synthesis_prompt: str,
    model: str = _GROQ_MODEL,
) -> str:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    payload = {
        "model": model,
        "messages": _build_groq_messages(history, synthesis_prompt),
        "temperature": 0.2,
    }
    body = await asyncio.to_thread(_post_rest_sync, _GROQ_URL, headers, payload, _GROQ_TIMEOUT)
    choices = body.get("choices") or []
    if not choices:
        raise CeoApiError("Groq không trả về phản hồi tổng hợp.", kind="other")
    msg = choices[0].get("message")
    if not isinstance(msg, dict):
        raise CeoApiError("Groq trả về message tổng hợp không hợp lệ.", kind="other")
    reply_text = str(msg.get("content") or "").strip()
    if not reply_text:
        raise CeoApiError("Groq trả về nội dung tổng hợp rỗng.", kind="other")
    return reply_text


async def _synthesize_after_tools(
    remaining_chain: list[tuple[str, str]],
    gemini_key: str,
    groq_key: str,
    history: list[dict[str, str]],
    user_text: str,
    ctx: CeoRuntime,
    steps_log: list[dict[str, Any]],
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None,
    error_kinds: list[str],
) -> tuple[str, str] | None:
    if not remaining_chain or not ctx.tool_records:
        return None
    synthesis_prompt = _build_synthesis_prompt(user_text, ctx.tool_records)
    for fb_provider, fb_model in _order_chain_with_cooldown(remaining_chain):
        try:
            _safe_step_update(on_step_update, f"Đang tổng hợp kết quả ({fb_model})...", steps_log)
            if fb_provider == "gemini" and gemini_key:
                reply = await _synthesize_with_gemini(gemini_key, fb_model, history, synthesis_prompt)
                return reply, fb_model
            if fb_provider == "groq" and groq_key:
                reply = await _synthesize_with_groq(groq_key, history, synthesis_prompt, model=fb_model)
                return reply, fb_model
        except Exception as exc:  # noqa: BLE001
            _mark_model_cooldown(fb_model, exc)
            _log_ceo_error(f"synthesis {fb_model}", exc)
            error_kinds.append(_classify_error(exc))
    return None


async def run_ceo_orchestration(
    message: str,
    history: list[dict[str, str]],
    locks: WorkerLocks,
    attachments: list[tuple[str, bytes]] | None = None,
    on_step_update: Callable[[str, list[dict[str, Any]]], None] | None = None,
) -> dict[str, Any]:
    """Điểm vào chính cho CEO Bot: chạy tuần tự Gemini -> Groq (không gửi tools sang OpenRouter)."""
    global _DOTENV_LOADED
    if not _DOTENV_LOADED:
        load_dotenv(override=False)
        _DOTENV_LOADED = True
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()

    if "your_" in gemini_key.lower():
        gemini_key = ""
    if "your_" in groq_key.lower():
        groq_key = ""

    if not gemini_key and not groq_key:
        _log_ceo_error("config", "Thiếu cả GEMINI_API_KEY và GROQ_API_KEY trong .env.")
        raise CeoUserError("Chưa cấu hình GEMINI_API_KEY hoặc GROQ_API_KEY trên máy chủ.")

    raw_chain: list[tuple[str, str]] = []
    if gemini_key:
        raw_chain.extend(("gemini", m) for m in _GEMINI_MODELS)
    if groq_key:
        raw_chain.extend(("groq", m) for m in _GROQ_MODELS)
    chain = _order_chain_with_cooldown(raw_chain)

    steps_log: list[dict[str, Any]] = []
    ctx = CeoRuntime(
        locks=locks,
        attachments=attachments,
        on_step_update=on_step_update,
        steps_log=steps_log,
        allow_telegram=_message_allows_telegram(message),
    )
    error_kinds: list[str] = []
    user_text = _build_user_prompt_text(message, ctx.attachments)

    try:
        for idx, (provider, model_name) in enumerate(chain):
            try:
                if not steps_log:
                    label = f"Đang phân tích lệnh ({model_name})..." if idx == 0 else f"Đang chuyển sang {model_name}..."
                    _safe_step_update(on_step_update, label, steps_log)
                if provider == "gemini":
                    reply, _ = await _try_gemini_model(
                        gemini_key, model_name, history, user_text, ctx, steps_log, on_step_update
                    )
                else:
                    reply, _ = await _try_groq_model(
                        groq_key, history, user_text, ctx, steps_log, on_step_update, model=model_name
                    )
                return {
                    "reply": reply,
                    "model_used": model_name,
                    "steps": steps_log,
                    "artifacts": ctx.artifacts,
                }
            except Exception as exc:  # noqa: BLE001
                _mark_model_cooldown(model_name, exc)
                _log_ceo_error(model_name, exc)
                error_kinds.append(_classify_error(exc))
                if steps_log:
                    fb = await _synthesize_after_tools(
                        chain[idx + 1 :],
                        gemini_key,
                        groq_key,
                        history,
                        user_text,
                        ctx,
                        steps_log,
                        on_step_update,
                        error_kinds,
                    )
                    if fb is not None:
                        return {
                            "reply": fb[0],
                            "model_used": fb[1],
                            "steps": steps_log,
                            "artifacts": ctx.artifacts,
                        }
                    return {
                        "reply": format_friendly_ceo_error(had_tools=True, error_kinds=error_kinds),
                        "model_used": model_name,
                        "steps": steps_log,
                        "artifacts": ctx.artifacts,
                    }

        raise CeoUserError(format_friendly_ceo_error(had_tools=False, error_kinds=error_kinds))
    finally:
        ctx.clear_attachments()
        if attachments is not None:
            attachments.clear()
