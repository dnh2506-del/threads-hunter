import asyncio
import csv
import io
import json
import os
import re
import sys
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

from core.auth import (  # noqa: E402
    AuthMiddleware,
    check_pin,
    clear_attempts,
    clear_session_cookie,
    is_locked_out,
    register_failed_attempt,
    set_session_cookie,
)

from core.browser import open_browser
from core.notifier import TelegramNotifier
from core.storage import Storage
from platforms.document_ai import (
    MAX_FILE_BYTES,
    _redact_secrets as _redact_doc_secrets,
    apply_duplicate_invoice_warning,
    build_invoice_key,
    export_all_documents_xlsx,
    export_document_xlsx,
    extract_document,
    unpack_extracted_documents,
)
from platforms.threads import ThreadsHunter, clean_post_content
from platforms.tiktok import TikTokBlockedError, TikTokHunter
from platforms.web_auditor import (
    AUDITS_DIR,
    VisualReviewError,
    audit_website,
    clear_audit_files,
    run_visual_review,
)
from core.video_maker import (
    ALLOWED_BGM_EXTS,
    ALLOWED_VIDEO_EXTS,
    MAX_BGM_FILE_BYTES,
    MAX_CLIP_FILE_BYTES,
    MAX_MONTAGE_CLIPS,
    MAX_PRODUCT_IMAGES,
    MAX_TOTAL_CLIPS_BYTES,
    MIN_MONTAGE_CLIPS,
    UPLOADS_DIR,
    VIDEOS_DIR,
    _cleanup_dir,
    clear_video_files,
    safe_video_path,
    save_product_image,
    scene_summary,
)
from platforms.video_studio import auto_edit_clip, create_video, parse_storyboard, revise_video
from platforms.ceo_bot import (
    ALLOWED_ATTACHMENT_EXTS,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENT_FILES,
    MAX_TOTAL_ATTACHMENT_BYTES,
    CeoUserError,
    WorkerLocks,
    _redact_secrets,
    format_friendly_ceo_error,
    run_ceo_orchestration,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "templates" / "index.html"
LOGIN_FILE = BASE_DIR / "templates" / "login.html"

app = FastAPI(title="Threads Hunter • AI Command Center")
app.add_middleware(AuthMiddleware)
AUDITS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static/audits", StaticFiles(directory=str(AUDITS_DIR)), name="audits")
VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static/videos", StaticFiles(directory=str(VIDEOS_DIR)), name="videos")

_audit_lock = threading.Lock()
_audit_running = False

# ---- Trạng thái săn (khóa chống chạy trùng khi Chrome đang mở profile) ----
_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "is_running": False,
    "progress_text": "Sẵn sàng",
    "step": 0,
    "total": 0,
    "found": 0,
    "new": 0,
    "sent": 0,
    "error": None,
}


def _set_state(**kwargs: Any) -> None:
    with _state_lock:
        _state.update(kwargs)


class LoginRequest(BaseModel):
    pin: str = Field("", max_length=128)


class HuntRequest(BaseModel):
    scrolls: int = Field(10, ge=1, le=200)
    min_likes: int = Field(100, ge=0)
    auto_send_telegram: bool = False
    keyword: str = Field("", max_length=200)
    show_browser: bool = True


def _hunt_worker(
    scrolls: int, min_likes: int, auto_send: bool, keyword: str, show_browser: bool
) -> None:
    """Chạy Playwright trong thread riêng, tách khỏi event loop của FastAPI."""
    try:
        hunter = ThreadsHunter(viral_threshold=min_likes)
        notifier = TelegramNotifier()
        counters = {"new": 0, "sent": 0}

        with Storage() as storage:

            def on_match(post: dict[str, Any]) -> None:
                if not storage.save_post(post):
                    return
                counters["new"] += 1
                if auto_send and notifier.send_post(post):
                    storage.mark_sent_by_post_id(post["platform"], post["post_id"])
                    counters["sent"] += 1
                _set_state(new=counters["new"], sent=counters["sent"])

            def on_progress(step: int, total: int, found: int) -> None:
                _set_state(
                    step=step,
                    total=total,
                    found=found,
                    progress_text=f"Đang cuộn {step}/{total} • trúng {found} bài • mới {counters['new']}",
                )

            _set_state(progress_text="Đang mở Chrome và tải feed Threads...")
            with open_browser(headless=not show_browser) as page:
                hunter.hunt(
                    page,
                    scrolls=scrolls,
                    on_match=on_match,
                    on_progress=on_progress,
                    keyword=keyword or None,
                )

        _set_state(
            is_running=False,
            progress_text=f"Hoàn tất: {counters['new']} bài mới, {counters['sent']} đã gửi Telegram",
        )
    except Exception as exc:  # noqa: BLE001
        _set_state(is_running=False, progress_text=f"Lỗi: {exc}", error=str(exc))


def _format_vn_time(raw: str | None) -> str:
    """Convert SQLite UTC timestamp ('YYYY-MM-DD HH:MM:SS') to Vietnam time (UTC+7)."""
    if not raw:
        return ""
    text = str(raw).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(text[:19], fmt) + timedelta(hours=7)
            return dt.strftime("%d/%m/%Y %H:%M")
        except ValueError:
            continue
    return text


def _serialize(row: dict[str, Any]) -> dict[str, Any]:
    kws = [k.strip() for k in (row.get("matched_keywords") or "").split(",") if k.strip()]
    category = row.get("category") or ""
    return {
        "id": row["id"],
        "platform": row["platform"],
        "author": row["author"],
        "content": clean_post_content(row["content"] or "") or (row["content"] or ""),
        "url": row["url"],
        "likes": row["likes"],
        "category": category,
        "is_viral": "VIRAL" in category,
        "is_pain": "ĐAU" in category,
        "keywords": kws,
        "sent": bool(row.get("sent")),
        "created_at": _format_vn_time(row.get("created_at")),
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(INDEX_FILE, media_type="text/html")


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(LOGIN_FILE, media_type="text/html")


@app.post("/api/login")
def api_login(req: LoginRequest, request: Request, response: Response) -> dict[str, bool]:
    ip = request.client.host if request.client else "unknown"
    if is_locked_out(ip):
        raise HTTPException(
            status_code=429,
            detail="Bạn đã nhập sai mã PIN quá nhiều lần. Vui lòng thử lại sau 5 phút.",
        )
    if not check_pin(req.pin):
        register_failed_attempt(ip)
        raise HTTPException(status_code=401, detail="Mã PIN không đúng.")
    clear_attempts(ip)
    set_session_cookie(response)
    return {"ok": True}


@app.post("/api/logout")
def api_logout(response: Response) -> dict[str, bool]:
    clear_session_cookie(response)
    return {"ok": True}


@app.get("/apple-touch-icon.png")
def apple_touch_icon() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "apple-touch-icon.png", media_type="image/png")


@app.get("/api/posts")
def api_posts(
    kind: str = Query("all", pattern="^(all|viral|pain)$"),
    q: str = "",
    sort: str = Query("latest", pattern="^(latest|likes)$"),
) -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.query_posts(kind=kind, search=q, sort=sort)
        return {"posts": [_serialize(r) for r in rows], "stats": storage.stats()}


@app.get("/api/posts/export")
def api_export(
    kind: str = Query("all", pattern="^(all|viral|pain)$"),
    q: str = "",
    sort: str = Query("latest", pattern="^(latest|likes)$"),
) -> Response:
    with Storage() as storage:
        rows = [_serialize(r) for r in storage.query_posts(kind=kind, search=q, sort=sort, limit=1_000_000)]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Tác giả", "Tim", "Phân loại", "Từ khóa", "Đã gửi Telegram", "Thời gian", "Link", "Nội dung"])
    for p in rows:
        writer.writerow([
            p["id"], p["author"], p["likes"], p["category"], ", ".join(p["keywords"]),
            "Có" if p["sent"] else "Không", p["created_at"], p["url"], p["content"],
        ])
    filename = f"threads_hunter_{datetime.now():%Y%m%d_%H%M}.csv"
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.delete("/api/posts")
def api_clear() -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.delete_all()
    return {"ok": True, "deleted": deleted}


@app.post("/api/hunt")
def api_hunt(req: HuntRequest) -> dict[str, Any]:
    with _state_lock:
        if _state["is_running"]:
            raise HTTPException(status_code=409, detail="Đang có một lượt săn chạy, vui lòng đợi hoàn tất.")
        _state.update(
            is_running=True,
            progress_text="Đang khởi động...",
            step=0,
            total=req.scrolls,
            found=0,
            new=0,
            sent=0,
            error=None,
        )
    threading.Thread(
        target=_hunt_worker,
        args=(req.scrolls, req.min_likes, req.auto_send_telegram, req.keyword.strip(), req.show_browser),
        daemon=True,
    ).start()
    return {"ok": True}


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    with _state_lock:
        return dict(_state)


@app.post("/api/posts/{post_id}/send")
def api_send(post_id: int) -> dict[str, Any]:
    with Storage() as storage:
        row = storage.get_post(post_id)
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết.")
        post = dict(row)
        post["content"] = clean_post_content(row["content"] or "") or (row["content"] or "")
        post["matched_keywords"] = [k.strip() for k in (row.get("matched_keywords") or "").split(",") if k.strip()]
        notifier = TelegramNotifier()
        if not notifier.is_configured:
            raise HTTPException(status_code=400, detail="Chưa cấu hình TELEGRAM_BOT_TOKEN / MY_CHAT_ID trong .env.")
        if not notifier.send_post(post):
            raise HTTPException(status_code=502, detail="Gửi Telegram thất bại, xem log server.")
        storage.mark_sent(post_id)
    return {"ok": True}


class AuditRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=500)


def _serialize_audit(row: dict[str, Any]) -> dict[str, Any]:
    report: dict[str, Any] = {}
    if row.get("report_json"):
        try:
            report = json.loads(row["report_json"])
        except Exception:
            report = {}
    visual_review: dict[str, Any] | None = None
    if row.get("visual_review_json"):
        try:
            visual_review = json.loads(row["visual_review_json"])
        except Exception:
            visual_review = None
    return {
        "id": row["id"],
        "audit_id": row["audit_id"],
        "url": row["url"],
        "final_url": row.get("final_url") or row["url"],
        "http_status": row.get("http_status", 0),
        "load_time_ms": row.get("load_time_ms", 0),
        "health_score": row.get("health_score", 0),
        "critical_count": row.get("critical_count", 0),
        "warning_count": row.get("warning_count", 0),
        "passed_count": row.get("passed_count", 0),
        "mobile_overflow": bool(row.get("mobile_overflow")),
        "mobile_overflow_px": report.get("mobile_overflow_px", 0),
        "screenshot_url": row.get("screenshot_url") or "",
        "desktop_screenshot_url": row.get("desktop_screenshot_path") or "",
        "visual_review": visual_review,
        "seo": report.get("seo") or {},
        "critical": report.get("critical") or [],
        "warning": report.get("warning") or [],
        "passed": report.get("passed") or [],
        "created_at": _format_vn_time(row.get("created_at")),
    }


@app.post("/api/audit")
async def api_run_audit(req: AuditRequest) -> dict[str, Any]:
    global _audit_running
    with _audit_lock:
        if _audit_running:
            raise HTTPException(
                status_code=409,
                detail="Đang có một phiên kiểm thử QA chạy, vui lòng đợi hoàn tất.",
            )
        _audit_running = True

    try:
        result = await asyncio.to_thread(audit_website, req.url)
        with Storage() as storage:
            row_id = storage.save_audit(result)
            row = storage.get_audit(row_id)
            stats = storage.audit_stats()
        return {"audit": _serialize_audit(row), "stats": stats}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Kiểm thử thất bại: {exc}") from exc
    finally:
        with _audit_lock:
            _audit_running = False


@app.get("/api/audits")
def api_list_audits() -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.list_audits()
        return {"audits": [_serialize_audit(r) for r in rows], "stats": storage.audit_stats()}


@app.delete("/api/audits")
def api_clear_audits() -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.clear_audits()
    try:
        clear_audit_files()
    except PermissionError:
        pass
    return {"ok": True, "deleted": len(rows)}


@app.delete("/api/audits/{audit_row_id}")
def api_delete_audit(audit_row_id: int) -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.delete_audit(audit_row_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi kiểm thử.")
    aid = deleted.get("audit_id")
    if aid:
        for suffix in ("", "_desktop"):
            try:
                (AUDITS_DIR / f"{aid}{suffix}.png").unlink(missing_ok=True)
            except PermissionError:
                pass
            except OSError:
                pass
    return {"ok": True}


@app.post("/api/audits/{audit_id}/visual-review")
async def api_visual_review(audit_id: str, force: bool = Query(False)) -> dict[str, Any]:
    with Storage() as storage:
        row = storage.get_audit(int(audit_id)) if audit_id.isdigit() else storage.get_audit_by_audit_id(audit_id)
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi kiểm thử.")
        if not force and row.get("visual_review_json"):
            try:
                cached = json.loads(row["visual_review_json"])
                if cached:
                    return {"visual_review": cached, "cached": True}
            except Exception:
                pass

    try:
        review = await asyncio.to_thread(
            run_visual_review, row["audit_id"], row.get("final_url") or row["url"]
        )
        with Storage() as storage:
            storage.save_visual_review(row["id"], review)
        return {"visual_review": review, "cached": False}
    except VisualReviewError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="AI Soi UI/UX gặp lỗi không xác định khi xử lý.") from exc


@app.delete("/api/posts/{post_id}")
def api_delete(post_id: int) -> dict[str, Any]:
    with Storage() as storage:
        if not storage.delete_post(post_id):
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết.")
    return {"ok": True}


# ---- TikTok Endpoints ----
_tiktok_lock = threading.Lock()
_tiktok_state: dict[str, Any] = {
    "is_running": False,
    "progress_text": "Sẵn sàng",
    "step": 0,
    "total": 0,
    "found": 0,
    "new": 0,
    "sent": 0,
    "error": None,
}
_tiktok_tasks: set[asyncio.Task] = set()


def _set_tiktok_state(**kwargs: Any) -> None:
    with _tiktok_lock:
        _tiktok_state.update(kwargs)


class TikTokHuntRequest(BaseModel):
    keyword: str = Field("", max_length=200)
    scroll_count: int = Field(3, ge=1, le=100)
    min_likes: int = Field(1000, ge=0)
    auto_send_telegram: bool = False
    show_browser: bool = True


def _tiktok_hunt_sync(req: TikTokHuntRequest) -> None:
    """Chạy trong thread (asyncio.to_thread); sync_playwright nằm trong TikTokHunter.hunt."""
    try:
        hunter = TikTokHunter(viral_threshold=req.min_likes)
        notifier = TelegramNotifier()
        counters = {"new": 0, "sent": 0}

        with Storage() as storage:

            def on_match(video: dict[str, Any]) -> None:
                if not storage.save_tiktok_video(video):
                    return
                counters["new"] += 1
                if req.auto_send_telegram:
                    post = _tiktok_to_post(video)
                    if notifier.send_post(post):
                        storage.mark_tiktok_sent_by_video_id(video["video_id"])
                        counters["sent"] += 1
                _set_tiktok_state(new=counters["new"], sent=counters["sent"])

            def on_progress(step: int, total: int, found: int) -> None:
                _set_tiktok_state(
                    step=step,
                    total=total,
                    found=found,
                    progress_text=f"Đang cuộn {step}/{total} • trúng {found} video • mới {counters['new']}",
                )

            hunter.hunt(
                keyword=req.keyword.strip() or None,
                scroll_count=req.scroll_count,
                headless=not req.show_browser,
                on_match=on_match,
                on_progress=on_progress,
                on_status=lambda t: _set_tiktok_state(progress_text=t),
            )
        _set_tiktok_state(
            is_running=False,
            progress_text=f"Hoàn tất: {counters['new']} video mới, {counters['sent']} đã gửi Telegram",
        )
    except TikTokBlockedError as exc:
        _set_tiktok_state(is_running=False, progress_text=f"Lỗi: {exc}", error=str(exc))
    except Exception as exc:  # noqa: BLE001
        _set_tiktok_state(is_running=False, progress_text=f"Lỗi: {exc}", error=str(exc))


async def _tiktok_hunt_runner(req: TikTokHuntRequest) -> None:
    await asyncio.to_thread(_tiktok_hunt_sync, req)


def _tiktok_to_post(row: dict[str, Any]) -> dict[str, Any]:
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
    extras = []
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


def _serialize_tiktok(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "video_id": row["video_id"],
        "author": row["author"],
        "description": row["description"] or "",
        "video_url": row["video_url"],
        "likes": row["likes"],
        "comments_count": row["comments_count"],
        "views_text": row["views_text"] or "",
        "is_viral": bool(row["is_viral"]),
        "is_pain": bool(row["is_pain_point"]),
        "sent": bool(row["sent_to_telegram"]),
        "created_at": _format_vn_time(row.get("created_at")),
    }


@app.post("/api/tiktok/hunt")
async def api_tiktok_hunt(req: TikTokHuntRequest) -> dict[str, Any]:
    with _tiktok_lock:
        if _tiktok_state["is_running"]:
            raise HTTPException(status_code=409, detail="Đang có một lượt săn TikTok chạy, vui lòng đợi hoàn tất.")
        _tiktok_state.update(
            is_running=True,
            progress_text="Đang khởi động...",
            step=0,
            total=req.scroll_count,
            found=0,
            new=0,
            sent=0,
            error=None,
        )
    task = asyncio.create_task(_tiktok_hunt_runner(req))
    _tiktok_tasks.add(task)
    task.add_done_callback(_tiktok_tasks.discard)
    return {"ok": True}


@app.get("/api/tiktok/status")
def api_tiktok_status() -> dict[str, Any]:
    with _tiktok_lock:
        return dict(_tiktok_state)


@app.get("/api/tiktok/videos")
def api_tiktok_videos(
    kind: str = Query("all", pattern="^(all|viral|pain)$"),
    q: str = "",
    sort: str = Query("newest", pattern="^(newest|likes)$"),
) -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.query_tiktok_videos(kind=kind, search=q, sort=sort)
        return {"videos": [_serialize_tiktok(r) for r in rows], "stats": storage.tiktok_stats()}


@app.get("/api/tiktok/export.csv")
def api_tiktok_export(
    kind: str = Query("all", pattern="^(all|viral|pain)$"),
    q: str = "",
    sort: str = Query("newest", pattern="^(newest|likes)$"),
) -> Response:
    with Storage() as storage:
        rows = [_serialize_tiktok(r) for r in storage.query_tiktok_videos(kind=kind, search=q, sort=sort, limit=1_000_000)]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Video ID", "Tác giả", "Tim", "Bình luận", "Lượt xem", "Viral", "Nỗi đau", "Đã gửi Telegram", "Thời gian", "Link", "Caption"])
    for v in rows:
        writer.writerow([
            v["id"], v["video_id"], v["author"], v["likes"], v["comments_count"], v["views_text"],
            "Có" if v["is_viral"] else "Không", "Có" if v["is_pain"] else "Không",
            "Có" if v["sent"] else "Không", v["created_at"], v["video_url"], v["description"],
        ])
    filename = f"tiktok_hunter_{datetime.now():%Y%m%d_%H%M}.csv"
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/tiktok/{video_row_id}/telegram")
def api_tiktok_telegram(video_row_id: int) -> dict[str, Any]:
    notifier = TelegramNotifier()
    if not notifier.is_configured:
        raise HTTPException(status_code=400, detail="Chưa cấu hình TELEGRAM_BOT_TOKEN / MY_CHAT_ID trong .env.")
    with Storage() as storage:
        row = storage.get_tiktok_video(video_row_id)
        if not row:
            raise HTTPException(status_code=404, detail="Không tìm thấy video.")
        if not notifier.send_post(_tiktok_to_post(row)):
            raise HTTPException(status_code=502, detail="Gửi Telegram thất bại, xem log server.")
        storage.mark_tiktok_sent(video_row_id)
    return {"ok": True}


@app.delete("/api/tiktok")
def api_tiktok_clear() -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.clear_tiktok_videos()
    return {"ok": True, "deleted": deleted}


@app.delete("/api/tiktok/{video_row_id}")
def api_tiktok_delete(video_row_id: int) -> dict[str, Any]:
    with Storage() as storage:
        if not storage.delete_tiktok_video(video_row_id):
            raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    return {"ok": True}


# ---- Video Studio Endpoints ----
_video_lock = threading.Lock()
_video_running = False


class VideoRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=6000)
    use_ai: bool = False
    voice: str = Field("nu_ke_chuyen", max_length=40)
    theme: str = Field("", max_length=24)
    product_images: list[str] = Field(default_factory=list, max_length=3)


class VideoReviseRequest(BaseModel):
    video_id: int
    instruction: str = Field(..., min_length=1, max_length=1200)
    voice: str = Field("", max_length=40)
    theme: str = Field("", max_length=24)


def _serialize_video(row: dict[str, Any]) -> dict[str, Any]:
    try:
        slides = json.loads(row.get("slides_json") or "[]")
    except Exception:
        slides = []
    board = parse_storyboard(row.get("storyboard_json"))
    raw_voice = str(row.get("voice") or "")
    raw_model = str(row.get("model_used") or "")
    is_auto_edit = (
        raw_voice.startswith("auto_edit")
        or raw_model.lower().startswith("auto_edit")
        or raw_model.lower().startswith("auto-edit")
    )
    style = "auto_edit" if is_auto_edit else ((board or {}).get("theme") or "ai_motion")
    aspect_ratio = "9:16"
    if is_auto_edit and ":" in raw_voice:
        tail = raw_voice.split(":", 1)[1]
        if tail in ("16:9", "9:16"):
            aspect_ratio = tail
    display_model = raw_model
    if is_auto_edit:
        if "edge-tts" in raw_model.lower():
            display_model = "Edge-TTS + FFmpeg"
        elif "montage" in raw_model.lower():
            display_model = "FFmpeg Montage"
        else:
            display_model = "Auto-Edit"
    return {
        "id": row["id"],
        "filename": row["filename"],
        "url": f"/static/videos/{row['filename']}",
        "download_url": f"/api/video/download/{row['filename']}",
        "title": row.get("title") or "",
        "voice": raw_voice,
        "style": style,
        "aspect_ratio": aspect_ratio,
        "is_auto_edit": is_auto_edit,
        "model_used": display_model,
        "voice_script": row.get("voice_script") or "",
        "slides": slides,
        "storyboard": None if is_auto_edit else board,
        "scene_summary": "" if is_auto_edit else scene_summary(board or {}),
        "revision_history": [] if is_auto_edit else ((board or {}).get("revision_history") or []),
        "duration": row.get("duration_sec") or 0,
        "created_at": _format_vn_time(row.get("created_at")),
    }


@app.post("/api/video/upload-images")
async def api_video_upload_images(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="Chưa chọn ảnh sản phẩm nào.")
    if len(files) > MAX_PRODUCT_IMAGES:
        raise HTTPException(status_code=400, detail=f"Chỉ cho phép đính kèm tối đa {MAX_PRODUCT_IMAGES} ảnh sản phẩm.")
    saved: list[str] = []
    try:
        for f in files:
            raw = await f.read()
            name = await asyncio.to_thread(save_product_image, raw, f.filename or "product.png")
            saved.append(name)
        return {"images": saved}
    except ValueError as exc:
        for name in saved:
            try:
                (UPLOADS_DIR / name).unlink(missing_ok=True)
            except OSError:
                pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        for name in saved:
            try:
                (UPLOADS_DIR / name).unlink(missing_ok=True)
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"Tải ảnh sản phẩm thất bại: {exc}") from exc


@app.post("/api/video/generate")
async def api_video_generate(req: VideoRequest) -> dict[str, Any]:
    global _video_running
    with _video_lock:
        if _video_running:
            raise HTTPException(status_code=409, detail="Đang có một video đang được dựng, vui lòng đợi hoàn tất.")
        _video_running = True
    try:
        result = await create_video(req.content, req.use_ai, req.voice, req.theme, req.product_images)
        with Storage() as storage:
            row_id = storage.save_video(result)
            row = storage.get_video(row_id)
        return {"video": _serialize_video(row)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Dựng video thất bại: {exc}") from exc
    finally:
        with _video_lock:
            _video_running = False


@app.post("/api/video/revise")
async def api_video_revise(req: VideoReviseRequest) -> dict[str, Any]:
    global _video_running
    with Storage() as storage:
        old = storage.get_video(req.video_id)
    if not old:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    if str(old.get("voice") or "").startswith("auto_edit") or str(old.get("model_used") or "").lower().startswith("auto_edit"):
        raise HTTPException(status_code=400, detail="Video Auto-Edit Clip không dùng Storyboard nên không áp dụng Chat Đạo diễn.")
    old_board = parse_storyboard(old.get("storyboard_json"))
    if not old_board:
        raise HTTPException(status_code=400, detail="Video đời cũ chưa có storyboard, hãy tạo video mới để chỉnh sửa.")
    with _video_lock:
        if _video_running:
            raise HTTPException(status_code=409, detail="Đang có một video đang được dựng, vui lòng đợi hoàn tất.")
        _video_running = True
    try:
        result = await revise_video(old_board, req.instruction, req.voice or old.get("voice") or "", req.theme)
        with Storage() as storage:
            row_id = storage.save_video(result)
            row = storage.get_video(row_id)
        return {"video": _serialize_video(row)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Sửa video thất bại: {exc}") from exc
    finally:
        with _video_lock:
            _video_running = False


async def _close_uploads(files: list[UploadFile | None]) -> None:
    for f in files:
        if f is not None:
            try:
                await f.close()
            except Exception:  # noqa: BLE001
                pass


async def _stream_upload_to_path(upload: UploadFile, dst: Path, max_bytes: int, label: str) -> int:
    written = 0
    with open(dst, "wb") as out_fh:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                max_mb = max_bytes // (1024 * 1024)
                raise ValueError(f"{label} vượt quá giới hạn tối đa {max_mb} MB.")
            await asyncio.to_thread(out_fh.write, chunk)
    return written


@app.post("/api/video/auto-edit")
async def api_video_auto_edit(
    clips: list[UploadFile] = File(...),
    bgm: UploadFile | None = File(None),
    aspect_ratio: str = Form("16:9"),
    clip_duration: float = Form(4.5),
    transition: str = Form("fade"),
    original_audio_mode: str = Form("keep_first"),
    opening_title: str = Form(""),
    middle_caption: str = Form(""),
    closing_title: str = Form(""),
    voiceover_text: str = Form(""),
    voice_gender: str = Form("female"),
) -> dict[str, Any]:
    global _video_running
    valid_clips = [c for c in (clips or []) if c is not None and (c.filename or "").strip()]
    if len(valid_clips) < MIN_MONTAGE_CLIPS or len(valid_clips) > MAX_MONTAGE_CLIPS:
        await _close_uploads([*(clips or []), bgm])
        raise HTTPException(
            status_code=400,
            detail=f"Vui lòng chọn từ {MIN_MONTAGE_CLIPS} đến {MAX_MONTAGE_CLIPS} video clip nguồn (.mp4, .mov, .webm).",
        )

    for c in valid_clips:
        c_ext = Path(os.path.basename(c.filename or "")).suffix.lower()
        if c_ext not in ALLOWED_VIDEO_EXTS:
            await _close_uploads([*(clips or []), bgm])
            raise HTTPException(
                status_code=400,
                detail=f"Clip '{os.path.basename(c.filename or '')}' không đúng định dạng (.mp4, .mov, .webm).",
            )

    has_bgm_upload = bgm is not None and bool((bgm.filename or "").strip())
    bgm_ext = ""
    if has_bgm_upload and bgm is not None:
        bgm_ext = Path(os.path.basename(bgm.filename or "")).suffix.lower()
        if bgm_ext not in ALLOWED_BGM_EXTS:
            await _close_uploads([*(clips or []), bgm])
            raise HTTPException(
                status_code=400,
                detail="File nhạc nền chỉ hỗ trợ định dạng .mp3, .wav hoặc .m4a.",
            )

    with _video_lock:
        if _video_running:
            await _close_uploads([*(clips or []), bgm])
            raise HTTPException(
                status_code=409,
                detail="Đang có một video đang được dựng, vui lòng đợi hoàn tất.",
            )
        _video_running = True

    work_dir = VIDEOS_DIR / f"tmp_ae_{uuid.uuid4().hex[:10]}"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        clip_entries: list[tuple[Path, str]] = []
        total_clip_bytes = 0
        try:
            for idx, up_clip in enumerate(valid_clips):
                orig_name = os.path.basename(up_clip.filename or f"clip_{idx + 1}.mp4")
                ext = Path(orig_name).suffix.lower()
                dst_clip = work_dir / f"raw_clip_{idx:02d}{ext}"
                size_i = await _stream_upload_to_path(
                    up_clip, dst_clip, MAX_CLIP_FILE_BYTES, f"Clip '{orig_name}'"
                )
                if size_i == 0:
                    raise ValueError(f"Clip '{orig_name}' bị rỗng (0 byte).")
                total_clip_bytes += size_i
                if total_clip_bytes > MAX_TOTAL_CLIPS_BYTES:
                    raise ValueError("Tổng dung lượng các clip vượt quá giới hạn 900 MB cho một lượt ghép.")
                clip_entries.append((dst_clip, orig_name))

            saved_bgm: Path | None = None
            if has_bgm_upload and bgm is not None:
                dst_bgm = work_dir / f"raw_bgm{bgm_ext}"
                bgm_size = await _stream_upload_to_path(bgm, dst_bgm, MAX_BGM_FILE_BYTES, "File nhạc nền")
                if bgm_size > 0:
                    saved_bgm = dst_bgm
        finally:
            await _close_uploads([*(clips or []), bgm])

        result = await auto_edit_clip(
            clip_entries=clip_entries,
            work_dir=work_dir,
            bgm_path=saved_bgm,
            aspect_ratio=aspect_ratio,
            clip_duration=clip_duration,
            transition=transition,
            original_audio_mode=original_audio_mode,
            opening_title=opening_title,
            middle_caption=middle_caption,
            closing_title=closing_title,
            voiceover_text=voiceover_text,
            voice_gender=voice_gender,
        )
        with Storage() as storage:
            row_id = storage.save_video(result)
            row = storage.get_video(row_id)
        return {"video": _serialize_video(row)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Ghép video Auto-Edit thất bại: {exc}") from exc
    finally:
        _cleanup_dir(work_dir)
        with _video_lock:
            _video_running = False


@app.get("/api/video/list")
def api_video_list() -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.list_videos()
    return {"videos": [_serialize_video(r) for r in rows if safe_video_path(r["filename"])]}


@app.get("/api/video/download/{filename}")
def api_video_download(filename: str) -> FileResponse:
    safe_name = os.path.basename(filename)
    path = safe_video_path(safe_name)
    if not path or safe_name != filename:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    return FileResponse(
        path,
        media_type="video/mp4",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.post("/api/video/clear")
def api_video_clear() -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.clear_videos()
    try:
        clear_video_files()
    except PermissionError:
        pass
    return {"ok": True, "deleted": deleted}


@app.delete("/api/video/{video_id}")
def api_video_delete(video_id: int) -> dict[str, Any]:
    with Storage() as storage:
        row = storage.delete_video(video_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy video.")
    path = safe_video_path(row["filename"])
    if path:
        try:
            path.unlink()
        except PermissionError:
            pass
    return {"ok": True}


# ---- Document AI Endpoints ----
def _serialize_document(row: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    if row.get("fields_json"):
        try:
            fields = json.loads(row["fields_json"])
        except Exception:
            fields = {}
    if row.get("items_json"):
        try:
            items = json.loads(row["items_json"])
        except Exception:
            items = []
    if row.get("warnings_json"):
        try:
            raw_warn = json.loads(row["warnings_json"])
            if isinstance(raw_warn, list):
                warnings = [str(w) for w in raw_warn if str(w).strip()]
        except Exception:
            warnings = []
    needs_review = bool(row.get("needs_review")) or bool(warnings)
    return {
        "id": row["id"],
        "filename": row["filename"],
        "file_type": row["file_type"],
        "doc_mode": row["doc_mode"],
        "doc_status": row.get("doc_status") or "Hợp lệ",
        "batch_id": row.get("batch_id") or "",
        "batch_name": row.get("batch_name") or "",
        "title": row.get("title") or row["filename"],
        "summary": row.get("summary") or "",
        "fields": fields,
        "items": items,
        "model_used": row.get("model_used") or "",
        "warnings": warnings,
        "needs_review": needs_review,
        "invoice_key": row.get("invoice_key") or "",
        "created_at": _format_vn_time(row.get("created_at")),
    }


@app.post("/api/documents/extract")
async def api_extract_document(
    file: UploadFile = File(...),
    doc_mode: str = Form("general"),
    custom_fields: str = Form(""),
    batch_id: str = Form(""),
    batch_name: str = Form(""),
) -> dict[str, Any]:
    try:
        file_bytes = await file.read(MAX_FILE_BYTES + 1)
        if len(file_bytes) > MAX_FILE_BYTES:
            raise ValueError("Dung lượng file vượt quá giới hạn tối đa 15 MB.")
        result = await asyncio.to_thread(
            extract_document,
            file_bytes,
            file.filename or "document",
            doc_mode,
            custom_fields,
        )
        sub_docs = unpack_extracted_documents(result)
        eff_batch_id = batch_id.strip()
        eff_batch_name = batch_name.strip()
        if len(sub_docs) > 1 and not eff_batch_id:
            eff_batch_id = f"multi_{uuid.uuid4().hex[:8]}"
            eff_batch_name = f"{file.filename or 'document'} ({len(sub_docs)} hóa đơn)"

        saved_rows: list[dict[str, Any]] = []
        with Storage() as storage:
            for sub in sub_docs:
                sub["batch_id"] = eff_batch_id
                sub["batch_name"] = eff_batch_name
                inv_key = str(sub.get("invoice_key") or "").strip()
                if not inv_key and sub.get("doc_mode") == "invoice":
                    inv_key = build_invoice_key(sub.get("fields") or {})
                sub["invoice_key"] = inv_key
                if inv_key:
                    apply_duplicate_invoice_warning(sub, storage.find_duplicate_invoice(inv_key))
                row_id = storage.save_document(sub)
                row = storage.get_document(row_id)
                if row:
                    saved_rows.append(_serialize_document(row))
            stats = storage.document_stats()
        return {
            "document": saved_rows[0],
            "documents": saved_rows,
            "batch_id": eff_batch_id,
            "batch_name": eff_batch_name,
            "stats": stats,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_redact_doc_secrets(str(exc))) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=_redact_doc_secrets(str(exc))) from exc


@app.get("/api/documents")
def api_list_documents() -> dict[str, Any]:
    with Storage() as storage:
        rows = storage.list_documents()
        return {"documents": [_serialize_document(r) for r in rows], "stats": storage.document_stats()}


@app.get("/api/documents/export-batch.xlsx")
def api_export_batch_documents(ids: str = Query(..., min_length=1)) -> Response:
    id_list = [int(x.strip()) for x in ids.split(",") if x.strip().isdigit()]
    if not id_list:
        raise HTTPException(status_code=400, detail="Danh sách ID tài liệu không hợp lệ.")
    with Storage() as storage:
        rows = storage.get_documents_by_ids(id_list)
    if not rows:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu nào trong lô.")
    docs = [_serialize_document(r) for r in rows]
    xlsx_bytes = export_all_documents_xlsx(docs)
    filename = f"document_ai_batch_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/documents/export-all.xlsx")
def api_export_all_documents() -> Response:
    with Storage() as storage:
        docs = [_serialize_document(r) for r in storage.list_documents(limit=500)]
    xlsx_bytes = export_all_documents_xlsx(docs)
    filename = f"document_ai_tong_hop_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/documents/{doc_id}/export.xlsx")
def api_export_document(doc_id: int) -> Response:
    with Storage() as storage:
        row = storage.get_document(doc_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")
    doc = _serialize_document(row)
    xlsx_bytes = export_document_xlsx(doc)
    filename = f"document_ai_{doc_id}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.delete("/api/documents")
def api_clear_documents() -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.clear_documents()
    return {"ok": True, "deleted": deleted}


@app.delete("/api/documents/batch/{batch_id}")
def api_delete_document_batch(batch_id: str) -> dict[str, Any]:
    with Storage() as storage:
        deleted = storage.delete_batch_documents(batch_id.strip())
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Không tìm thấy lô tài liệu.")
    return {"ok": True, "deleted": deleted}


@app.delete("/api/documents/{doc_id}")
def api_delete_document(doc_id: int) -> dict[str, Any]:
    with Storage() as storage:
        if not storage.delete_document(doc_id):
            raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")
    return {"ok": True}


# ---- CEO Bot (Tổng quản AI) Endpoints ----
_ceo_lock = threading.Lock()
_ceo_running = False
_ceo_active_job_id = ""
_ceo_jobs: dict[str, dict[str, Any]] = {}
_ceo_tasks: set[asyncio.Task] = set()
_CEO_JOB_TTL_SECONDS = 30 * 60


def _ceo_worker_meta(name: str) -> tuple[threading.Lock, str]:
    if name == "threads":
        return _state_lock, "Threads Hunter"
    if name == "tiktok":
        return _tiktok_lock, "TikTok Hunter"
    if name == "audit":
        return _audit_lock, "QA Web Auditor"
    if name == "video":
        return _video_lock, "Video Studio"
    raise ValueError(f"Unknown worker: {name}")


def _ceo_is_worker_busy(name: str) -> bool:
    lock, _ = _ceo_worker_meta(name)
    if not lock.acquire(blocking=False):
        return True
    try:
        if name == "threads":
            return bool(_state.get("is_running"))
        if name == "tiktok":
            return bool(_tiktok_state.get("is_running"))
        if name == "audit":
            return bool(_audit_running)
        if name == "video":
            return bool(_video_running)
        return False
    finally:
        lock.release()


def _ceo_try_acquire_worker(name: str) -> tuple[bool, str]:
    global _audit_running, _video_running
    lock, label = _ceo_worker_meta(name)
    if not lock.acquire(blocking=False):
        return False, f"{label} đang bận ở tab khác, vui lòng đợi hoàn tất rồi thử lại."
    try:
        if name == "threads":
            if _state.get("is_running"):
                return False, "Threads Hunter đang chạy săn ở tab Threads, vui lòng đợi hoàn tất."
            _state["is_running"] = True
            return True, ""
        if name == "tiktok":
            if _tiktok_state.get("is_running"):
                return False, "TikTok Hunter đang chạy săn ở tab TikTok, vui lòng đợi hoàn tất."
            _tiktok_state["is_running"] = True
            return True, ""
        if name == "audit":
            if _audit_running:
                return False, "QA Web Auditor đang chạy ở tab QA, vui lòng đợi hoàn tất."
            _audit_running = True
            return True, ""
        if name == "video":
            if _video_running:
                return False, "Video Studio đang dựng một video khác, vui lòng đợi hoàn tất."
            _video_running = True
            return True, ""
        return False, f"Worker không hợp lệ: {name}"
    finally:
        lock.release()


async def _ceo_release_worker(name: str) -> None:
    global _audit_running, _video_running
    lock, _ = _ceo_worker_meta(name)
    for _ in range(40):
        if lock.acquire(blocking=False):
            try:
                if name == "threads":
                    _state["is_running"] = False
                elif name == "tiktok":
                    _tiktok_state["is_running"] = False
                elif name == "audit":
                    _audit_running = False
                elif name == "video":
                    _video_running = False
                return
            finally:
                lock.release()
        await asyncio.sleep(0.01)


_CEO_WORKER_LOCKS = WorkerLocks(
    try_acquire=_ceo_try_acquire_worker,
    release=_ceo_release_worker,
    is_busy=_ceo_is_worker_busy,
    update_threads_state=_set_state,
    update_tiktok_state=_set_tiktok_state,
)


def _prune_ceo_jobs() -> None:
    now_ts = datetime.now().timestamp()
    stale_ids = [
        jid
        for jid, job in _ceo_jobs.items()
        if job.get("status") != "running" and (now_ts - float(job.get("_ts", now_ts))) > _CEO_JOB_TTL_SECONDS
    ]
    for jid in stale_ids:
        _ceo_jobs.pop(jid, None)
    if len(_ceo_jobs) > 25:
        ordered = sorted(
            _ceo_jobs.items(),
            key=lambda kv: float(kv[1].get("_ts", 0.0)),
        )
        for jid, job in ordered[:-25]:
            if job.get("status") != "running":
                _ceo_jobs.pop(jid, None)


def _public_ceo_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "current_step": job.get("current_step") or "",
        "steps": list(job.get("steps") or []),
        "reply": job.get("reply") or "",
        "model_used": job.get("model_used") or "",
        "artifacts": list(job.get("artifacts") or []),
        "error": job.get("error"),
        "created_at": job.get("created_at") or "",
        "finished_at": job.get("finished_at") or "",
    }


def _parse_json_list(raw: Any) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _serialize_ceo_message(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "role": "assistant" if row.get("role") == "assistant" else "user",
        "content": row.get("content") or "",
        "attachments": _parse_json_list(row.get("attachments_json")),
        "steps": _parse_json_list(row.get("steps_json")),
        "artifacts": _parse_json_list(row.get("artifacts_json")),
        "model_used": row.get("model_used") or "",
        "created_at": _format_vn_time(row.get("created_at")),
    }


def _save_ceo_message_safe(
    role: str,
    content: str,
    attachments: list[dict[str, Any]] | None = None,
    steps: list[dict[str, Any]] | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    model_used: str = "",
) -> None:
    try:
        with Storage() as storage:
            storage.add_ceo_message(
                role=role,
                content=content,
                attachments=attachments,
                steps=steps,
                artifacts=artifacts,
                model_used=model_used,
            )
    except Exception as exc:  # noqa: BLE001
        print(f"[CEO AI] Loi luu lich su chat: {_redact_secrets(str(exc))}", flush=True)


async def _ceo_job_runner(
    job_id: str,
    message: str,
    history: list[dict[str, str]],
    attachments: list[tuple[str, bytes]],
) -> None:
    global _ceo_running, _ceo_active_job_id
    job = _ceo_jobs.get(job_id)

    def on_step_update(current_step: str, steps: list[dict[str, Any]]) -> None:
        if job is not None:
            job["current_step"] = current_step
            job["steps"] = steps

    try:
        result = await run_ceo_orchestration(
            message=message,
            history=history,
            locks=_CEO_WORKER_LOCKS,
            attachments=attachments,
            on_step_update=on_step_update,
        )
        if job is not None:
            job["status"] = "done"
            job["current_step"] = "Hoàn tất"
            job["steps"] = result.get("steps") or job.get("steps") or []
            job["reply"] = result.get("reply") or ""
            job["model_used"] = result.get("model_used") or ""
            job["artifacts"] = result.get("artifacts") or []
            job["finished_at"] = datetime.now().strftime("%H:%M:%S")
    except CeoUserError as exc:
        friendly_reply = str(exc)
        if job is not None:
            job["status"] = "error"
            job["current_step"] = "Gặp lỗi"
            job["error"] = friendly_reply
            job["reply"] = friendly_reply
            job["finished_at"] = datetime.now().strftime("%H:%M:%S")
    except Exception as exc:  # noqa: BLE001
        print(f"[CEO AI] Loi job runner: {_redact_secrets(str(exc))}", flush=True)
        had_tools = bool(job and job.get("steps"))
        friendly_reply = format_friendly_ceo_error(exc, had_tools=had_tools)
        if job is not None:
            job["status"] = "error"
            job["current_step"] = "Gặp lỗi"
            job["error"] = friendly_reply
            job["reply"] = friendly_reply
            job["finished_at"] = datetime.now().strftime("%H:%M:%S")
    finally:
        attachments.clear()
        attachments = []
        for _ in range(200):
            if _ceo_lock.acquire(blocking=False):
                try:
                    if job is not None and (job.get("reply") or "").strip():
                        _save_ceo_message_safe(
                            role="assistant",
                            content=str(job.get("reply") or ""),
                            steps=list(job.get("steps") or []),
                            artifacts=list(job.get("artifacts") or []),
                            model_used=str(job.get("model_used") or ""),
                        )
                    _ceo_running = False
                    _ceo_active_job_id = ""
                    break
                finally:
                    _ceo_lock.release()
            await asyncio.sleep(0.01)
        _prune_ceo_jobs()


def _parse_ceo_history(raw_history: str) -> list[dict[str, str]]:
    try:
        parsed = json.loads(raw_history or "[]")
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, str]] = []
    for item in parsed[-10:]:
        if not isinstance(item, dict):
            continue
        role = "assistant" if item.get("role") == "assistant" else "user"
        text = str(item.get("text") or "").strip()[:2000]
        if text:
            out.append({"role": role, "text": text})
    return out


@app.post("/api/ceo")
async def api_ceo_run(
    message: str = Form(""),
    history: str = Form("[]"),
    files: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    global _ceo_running, _ceo_active_job_id
    clean_msg = (message or "").strip()[:4000]
    valid_uploads = [f for f in (files or []) if f is not None and bool((f.filename or "").strip())]

    attachments: list[tuple[str, bytes]] = []
    total_bytes = 0
    try:
        if len(valid_uploads) > MAX_ATTACHMENT_FILES:
            raise HTTPException(
                status_code=400,
                detail=f"Chỉ cho phép đính kèm tối đa {MAX_ATTACHMENT_FILES} tệp trong một lần gửi.",
            )

        for f in valid_uploads:
            fname = os.path.basename(f.filename or "attachment")
            ext = Path(fname).suffix.lower()
            if ext not in ALLOWED_ATTACHMENT_EXTS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Tệp '{fname}' không đúng định dạng hỗ trợ (chỉ nhận .pdf, .png, .jpg, .jpeg, .webp, .xml).",
                )
            raw = await f.read(MAX_ATTACHMENT_BYTES + 1)
            if not raw:
                raise HTTPException(status_code=400, detail=f"Tệp '{fname}' bị rỗng (0 byte).")
            if len(raw) > MAX_ATTACHMENT_BYTES:
                raw = b""
                raise HTTPException(
                    status_code=400,
                    detail=f"Tệp '{fname}' vượt quá giới hạn tối đa 15 MB.",
                )
            total_bytes += len(raw)
            if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
                raw = b""
                raise HTTPException(
                    status_code=400,
                    detail="Tổng dung lượng các tệp đính kèm vượt quá giới hạn tối đa 50 MB.",
                )
            attachments.append((fname, raw))
    except Exception:
        attachments.clear()
        raise
    finally:
        await _close_uploads(list(files or []))

    if not clean_msg and not attachments:
        raise HTTPException(status_code=400, detail="Vui lòng nhập câu lệnh hoặc đính kèm tệp PDF, Ảnh hoặc XML.")
    if not clean_msg and attachments:
        clean_msg = (
            f"Hãy trích xuất dữ liệu từ {len(attachments)} tệp đính kèm này."
            if len(attachments) > 1
            else "Hãy trích xuất dữ liệu từ tệp đính kèm này."
        )

    attachments_meta = [{"name": fname, "size": len(raw)} for fname, raw in attachments]

    if not _ceo_lock.acquire(blocking=False):
        attachments.clear()
        raise HTTPException(
            status_code=409,
            detail="Tổng quản AI đang xử lý một lệnh khác, vui lòng đợi hoàn tất.",
        )
    try:
        if _ceo_running:
            attachments.clear()
            raise HTTPException(
                status_code=409,
                detail="Tổng quản AI đang xử lý một lệnh khác, vui lòng đợi hoàn tất.",
            )
        job_id = uuid.uuid4().hex[:12]
        _ceo_running = True
        _ceo_active_job_id = job_id
        _ceo_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "current_step": "Đang khởi động Tổng quản AI...",
            "steps": [],
            "reply": "",
            "model_used": "",
            "artifacts": [],
            "error": None,
            "created_at": datetime.now().strftime("%H:%M:%S"),
            "finished_at": "",
            "_ts": datetime.now().timestamp(),
        }
        _save_ceo_message_safe(
            role="user",
            content=clean_msg,
            attachments=attachments_meta,
        )
    finally:
        _ceo_lock.release()

    history_list = _parse_ceo_history(history)
    task = asyncio.create_task(_ceo_job_runner(job_id, clean_msg, history_list, attachments))
    attachments = []
    _ceo_tasks.add(task)
    task.add_done_callback(_ceo_tasks.discard)
    return {"job_id": job_id, "status": "running"}


@app.get("/api/ceo/status")
def api_ceo_status() -> dict[str, Any]:
    if not _ceo_lock.acquire(blocking=False):
        return {"is_running": True, "active_job_id": _ceo_active_job_id}
    try:
        return {"is_running": bool(_ceo_running), "active_job_id": _ceo_active_job_id}
    finally:
        _ceo_lock.release()


@app.get("/api/ceo/history")
def api_ceo_history(limit: int = Query(50, ge=1, le=50)) -> dict[str, Any]:
    with _ceo_lock:
        active_job_id = _ceo_active_job_id if _ceo_running else ""
        with Storage() as storage:
            rows = storage.list_ceo_messages(limit=limit)
    return {
        "messages": [_serialize_ceo_message(r) for r in rows],
        "active_job_id": active_job_id,
    }


@app.post("/api/ceo/history/clear")
def api_ceo_history_clear() -> dict[str, Any]:
    if not _ceo_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail="CEO AI đang xử lý một lệnh, vui lòng đợi hoàn tất trước khi tạo cuộc trò chuyện mới.",
        )
    try:
        if _ceo_running:
            raise HTTPException(
                status_code=409,
                detail="CEO AI đang xử lý một lệnh, vui lòng đợi hoàn tất trước khi tạo cuộc trò chuyện mới.",
            )
        with Storage() as storage:
            deleted = storage.clear_ceo_messages()
        return {"ok": True, "deleted": deleted}
    finally:
        _ceo_lock.release()


@app.get("/api/ceo/jobs/{job_id}")
def api_ceo_job_detail(job_id: str) -> dict[str, Any]:
    clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id or "")
    job = _ceo_jobs.get(clean_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy phiên xử lý của Tổng quản AI.")
    return _public_ceo_job(job)
