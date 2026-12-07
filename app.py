import asyncio
import csv
import io
import json
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.browser import open_browser
from core.notifier import TelegramNotifier
from core.storage import Storage
from platforms.document_ai import (
    export_all_documents_xlsx,
    export_document_xlsx,
    extract_document,
)
from platforms.threads import ThreadsHunter, clean_post_content
from platforms.web_auditor import AUDITS_DIR, audit_website

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "templates" / "index.html"

app = FastAPI(title="Threads Hunter • AI Command Center")
AUDITS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static/audits", StaticFiles(directory=str(AUDITS_DIR)), name="audits")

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
    for row in rows:
        aid = row.get("audit_id")
        if aid:
            png = AUDITS_DIR / f"{aid}.png"
            try:
                png.unlink(missing_ok=True)
            except OSError:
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
        png = AUDITS_DIR / f"{aid}.png"
        if png.exists():
            try:
                png.unlink()
            except OSError:
                pass
    return {"ok": True}


@app.delete("/api/posts/{post_id}")
def api_delete(post_id: int) -> dict[str, Any]:
    with Storage() as storage:
        if not storage.delete_post(post_id):
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết.")
    return {"ok": True}


# ---- Document AI Endpoints ----
def _serialize_document(row: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    items: list[dict[str, Any]] = []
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
        file_bytes = await file.read()
        result = await asyncio.to_thread(
            extract_document,
            file_bytes,
            file.filename or "document",
            doc_mode,
            custom_fields,
        )
        result["batch_id"] = batch_id.strip()
        result["batch_name"] = batch_name.strip()
        with Storage() as storage:
            row_id = storage.save_document(result)
            row = storage.get_document(row_id)
            stats = storage.document_stats()
        return {"document": _serialize_document(row), "stats": stats}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc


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
