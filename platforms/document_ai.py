import base64
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

MAX_FILE_BYTES = 15 * 1024 * 1024  # 15 MB

ALLOWED_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

MODE_LABELS = {
    "invoice": "Hóa đơn / Biên lai",
    "cv": "CV / Hồ sơ",
    "general": "Tài liệu chung",
}

_MODE_PROMPTS = {
    "invoice": (
        "Hãy trích xuất thông tin từ HÓA ĐƠN / BIÊN LAI này thành JSON thuần (không kèm giải thích).\n"
        "Cấu trúc JSON bắt buộc:\n"
        "{\n"
        '  "doc_status": "Hợp lệ" hoặc "Sai loại tài liệu",\n'
        '  "title": "Tên ngắn gọn (ví dụ: Hóa đơn - Tên nhà cung cấp)",\n'
        '  "summary": "Tóm tắt ngắn gọn nội dung hóa đơn 1-2 câu bằng tiếng Việt",\n'
        '  "fields": {\n'
        '    "Nhà cung cấp": "...",\n'
        '    "Số hóa đơn": "...",\n'
        '    "Ngày lập": "...",\n'
        '    "MST": "...",\n'
        '    "Tổng tiền": "...",\n'
        '    "Thuế VAT": "...",\n'
        '    "Phương thức thanh toán": "..."\n'
        "  },\n"
        '  "items": [\n'
        '    {"Tên hàng/dịch vụ": "...", "Số lượng": "...", "Đơn giá": "...", "Thành tiền": "..."}\n'
        "  ]\n"
        "}\n"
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
_MODEL_COOLDOWN: dict[str, float] = {}
_COOLDOWN_SECONDS = 60.0


def _is_on_cooldown(model_key: str) -> bool:
    until = _MODEL_COOLDOWN.get(model_key, 0.0)
    return time.monotonic() < until


def _mark_cooldown_if_needed(model_key: str, err_msg: str) -> None:
    if "HTTP 429" in err_msg or "HTTP 404" in err_msg:
        _MODEL_COOLDOWN[model_key] = time.monotonic() + _COOLDOWN_SECONDS


def _redact_secrets(text: str) -> str:
    """Ensure API keys or auth tokens never appear in error messages."""
    cleaned = re.sub(r"([?&]key=)[^&\s]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", cleaned, flags=re.IGNORECASE)
    for env_name in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
        val = os.getenv(env_name, "").strip()
        if val and len(val) > 6:
            cleaned = cleaned.replace(val, "[REDACTED]")
    return cleaned


def _strip_json_fences(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Phản hồi JSON không phải đối tượng hợp lệ.")
    return data


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int = 60,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {_redact_secrets(err_body or exc.reason)}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Lỗi kết nối mạng: {_redact_secrets(str(exc.reason))}") from exc


def _call_gemini(
    api_key: str,
    model: str,
    prompt: str,
    b64_data: str,
    mime_type: str,
) -> dict[str, Any]:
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
            "responseMimeType": "application/json",
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    resp = _http_post_json(url, payload, headers, timeout=25)
    candidates = resp.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini không trả về nội dung.")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    return _strip_json_fences(text)


def _call_openai_vision(
    url: str,
    api_key: str,
    model: str,
    prompt: str,
    b64_data: str,
    mime_type: str,
    extra_headers: dict[str, str] | None = None,
    timeout: int = 25,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if extra_headers:
        headers.update(extra_headers)
    payload = {
        "model": model,
        "temperature": 0.1,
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
    content = (choices[0].get("message") or {}).get("content") or ""
    return _strip_json_fences(content)


def _normalize_extraction(
    raw: dict[str, Any],
    filename: str,
    file_type: str,
    doc_mode: str,
    model_used: str,
) -> dict[str, Any]:
    fields_raw = raw.get("fields")
    fields: dict[str, str] = {}
    if isinstance(fields_raw, dict):
        for k, v in fields_raw.items():
            fields[str(k)] = "" if v is None else str(v)

    items_raw = raw.get("items")
    items: list[dict[str, str]] = []
    if isinstance(items_raw, list):
        for it in items_raw:
            if isinstance(it, dict):
                items.append({str(k): ("" if v is None else str(v)) for k, v in it.items()})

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

    return {
        "filename": filename,
        "file_type": file_type,
        "doc_mode": doc_mode,
        "doc_status": doc_status,
        "title": title,
        "summary": summary,
        "fields": fields,
        "items": items,
        "model_used": model_used,
    }


def extract_document(
    file_bytes: bytes,
    filename: str,
    doc_mode: str = "general",
    custom_fields: str = "",
) -> dict[str, Any]:
    """
    Extract structured data from PDF/image bytes in memory using a 4-tier AI fallback chain.
    Never writes uploaded user files to disk and never exposes API keys.
    """
    if doc_mode not in _MODE_PROMPTS:
        raise ValueError("Chế độ trích xuất không hợp lệ (chỉ hỗ trợ invoice, cv, general).")
    if not file_bytes:
        raise ValueError("File tải lên bị rỗng.")
    if len(file_bytes) > MAX_FILE_BYTES:
        raise ValueError("Dung lượng file vượt quá giới hạn tối đa 15 MB.")

    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_MIME_BY_EXT:
        raise ValueError("Định dạng file không hỗ trợ. Vui lòng chọn .pdf, .png, .jpg, .jpeg hoặc .webp.")

    mime_type = ALLOWED_MIME_BY_EXT[ext]
    is_pdf = ext == ".pdf"
    b64_data = base64.b64encode(file_bytes).decode("ascii")
    prompt = _MODE_PROMPTS[doc_mode]
    custom_clean = (custom_fields or "").strip()
    if doc_mode == "general" and custom_clean:
        cols = [c.strip() for c in custom_clean.split(",") if c.strip()]
        cols_list = ", ".join(f'"{c}"' for c in cols) if cols else f'"{custom_clean}"'
        prompt += (
            f"\n\nLƯU Ý QUAN TRỌNG: Người dùng chỉ định các cột/trường ưu tiên cần lấy gồm: {cols_list}.\n"
            f"Hãy ưu tiên bóc tách chính xác các cột này làm key trong từng phần tử của mảng `items` "
            f"(mỗi dòng là một đối tượng có đúng các key: {cols_list}), đồng thời tóm tắt các thông tin tổng quan vào `fields`."
        )

    load_dotenv()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()

    errors: list[str] = []

    # Tier 1 & Tier 2: Gemini (supports both PDF and Images)
    if gemini_key:
        for model in ("gemini-4-hydrogen", "gemini-3.6-flash"):
            if _is_on_cooldown(model):
                errors.append(f"{model}: đang tạm nghỉ 60s do 429/404")
                continue
            try:
                parsed = _call_gemini(gemini_key, model, prompt, b64_data, mime_type)
                return _normalize_extraction(parsed, filename, ext.lstrip("."), doc_mode, model)
            except Exception as exc:  # noqa: BLE001
                msg = _redact_secrets(str(exc))
                _mark_cooldown_if_needed(model, msg)
                errors.append(f"{model}: {msg}")
    else:
        errors.append("Thiếu GEMINI_API_KEY trong .env")

    # Tier 3: Groq Vision (Images only; skip PDF cleanly)
    if not is_pdf:
        if groq_key:
            model = "meta-llama/llama-4-scout-17b-16e-instruct"
            if _is_on_cooldown(model):
                errors.append("Groq: đang tạm nghỉ 60s do 429/404")
            else:
                try:
                    parsed = _call_openai_vision(
                        "https://api.groq.com/openai/v1/chat/completions",
                        groq_key,
                        model,
                        prompt,
                        b64_data,
                        mime_type,
                        timeout=15,
                    )
                    return _normalize_extraction(parsed, filename, ext.lstrip("."), doc_mode, model)
                except Exception as exc:  # noqa: BLE001
                    msg = _redact_secrets(str(exc))
                    _mark_cooldown_if_needed(model, msg)
                    errors.append(f"Groq: {msg}")
        else:
            errors.append("Thiếu GROQ_API_KEY trong .env")

    # Tier 4: OpenRouter Free Vision (Images only)
    if not is_pdf:
        if openrouter_key:
            model = "openrouter/free"
            if _is_on_cooldown(model):
                errors.append("OpenRouter: đang tạm nghỉ 60s do 429/404")
            else:
                try:
                    parsed = _call_openai_vision(
                        "https://openrouter.ai/api/v1/chat/completions",
                        openrouter_key,
                        model,
                        prompt,
                        b64_data,
                        mime_type,
                        extra_headers={"X-Title": "Threads Hunter"},
                        timeout=35,
                    )
                    return _normalize_extraction(parsed, filename, ext.lstrip("."), doc_mode, model)
                except Exception as exc:  # noqa: BLE001
                    msg = _redact_secrets(str(exc))
                    _mark_cooldown_if_needed(model, msg)
                    errors.append(f"OpenRouter: {msg}")
        else:
            errors.append("Thiếu OPENROUTER_API_KEY trong .env")

    if is_pdf and not gemini_key:
        raise RuntimeError(
            "File PDF cần GEMINI_API_KEY trong file .env (Groq/OpenRouter chỉ hỗ trợ ảnh)."
        )

    reason = " | ".join(errors[:3])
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


_INVALID_FILL = PatternFill("solid", fgColor="FEE2E2")
_INVALID_FONT = Font(bold=True, color="991B1B", size=11)


_MONEY_COL_RE = re.compile(r"(tổng tiền|đơn giá|thành tiền|thuế vat|giá bán|số tiền|chi phí|doanh thu)", re.IGNORECASE)
_MONEY_NUM_RE = re.compile(r"^[\d.,]+$")
_VND_FORMAT = '#,##0"đ"'


def _parse_vnd_amount(val: Any) -> int | float | str:
    """Convert Vietnamese currency strings like '39.250đ' or '39,250' to int/float for Excel SUM."""
    if isinstance(val, (int, float)):
        return val
    raw = str(val or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"(?:vnđ|vnd|đ|₫|\s+)", "", raw, flags=re.IGNORECASE)
    if not cleaned or not _MONEY_NUM_RE.match(cleaned):
        return raw

    # Handle thousand separators: 39.250 / 1.250.000 / 39,250 / 1,250,000
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
        return int(cleaned.replace(".", ""))
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", cleaned):
        return int(cleaned.replace(",", ""))
    if re.fullmatch(r"\d+", cleaned):
        return int(cleaned)
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d{1,2}", cleaned):
        return float(cleaned.replace(".", "").replace(",", "."))
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+\.\d{1,2}", cleaned):
        return float(cleaned.replace(",", ""))
    return raw


def _apply_money_format(ws: Any, money_col_indices: set[int]) -> None:
    if not money_col_indices:
        return
    for row in ws.iter_rows(min_row=2):
        for col_idx in money_col_indices:
            if col_idx <= len(row):
                cell = row[col_idx - 1]
                if isinstance(cell.value, (int, float)):
                    cell.number_format = _VND_FORMAT


def _style_sheet(ws: Any) -> None:
    for cell in ws[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = _THIN_BORDER
    ws.row_dimensions[1].height = 24

    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = _CELL_ALIGN
            cell.border = _THIN_BORDER
            if str(cell.value or "").strip() == "Sai loại tài liệu":
                cell.fill = _INVALID_FILL
                cell.font = _INVALID_FONT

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

    ws_overview = wb.active
    ws_overview.title = "Tổng quan"
    ws_overview.append(["Trường thông tin", "Giá trị"])
    ws_overview.append(["Tiêu đề", doc.get("title", "")])
    ws_overview.append(["Trạng thái", doc.get("doc_status", "Hợp lệ")])
    ws_overview.append(["File gốc", doc.get("filename", "")])
    ws_overview.append(["Chế độ", MODE_LABELS.get(doc.get("doc_mode", ""), doc.get("doc_mode", ""))])
    ws_overview.append(["Model AI", doc.get("model_used", "")])
    ws_overview.append(["Thời gian (UTC+7)", doc.get("created_at", "")])
    ws_overview.append(["Tóm tắt", doc.get("summary", "")])
    for k, v in (doc.get("fields") or {}).items():
        key_str = str(k)
        val_out = _parse_vnd_amount(v) if _MONEY_COL_RE.search(key_str) else str(v)
        ws_overview.append([key_str, val_out])
        if isinstance(val_out, (int, float)):
            ws_overview.cell(row=ws_overview.max_row, column=2).number_format = _VND_FORMAT
    _style_sheet(ws_overview)

    ws_items = wb.create_sheet(title="Chi tiết")
    items = doc.get("items") or []
    if items:
        headers = list(dict.fromkeys(k for it in items for k in it.keys()))
        money_cols = {idx for idx, h in enumerate(headers, 1) if _MONEY_COL_RE.search(h)}
        ws_items.append(headers)
        for it in items:
            row_vals = [
                _parse_vnd_amount(it.get(h, "")) if idx in money_cols else str(it.get(h, ""))
                for idx, h in enumerate(headers, 1)
            ]
            ws_items.append(row_vals)
        _apply_money_format(ws_items, money_cols)
    else:
        ws_items.append(["Thông báo"])
        ws_items.append(["Không có dòng chi tiết nào được trích xuất."])
    _style_sheet(ws_items)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_all_documents_xlsx(docs: list[dict[str, Any]]) -> bytes:
    """Export all extraction history (or a selected batch) into a 2-sheet Excel workbook."""
    wb = Workbook()

    ws_overview = wb.active
    ws_overview.title = "Tổng quan"

    all_field_keys: list[str] = []
    for d in docs:
        for k in (d.get("fields") or {}).keys():
            ks = str(k)
            if ks not in all_field_keys:
                all_field_keys.append(ks)

    base_headers = ["ID", "Tiêu đề", "Trạng thái", "File gốc", "Chế độ", "Model AI", "Thời gian (UTC+7)", "Tóm tắt"]
    overview_headers = [*base_headers, *all_field_keys]
    overview_money_cols = {idx for idx, h in enumerate(overview_headers, 1) if _MONEY_COL_RE.search(h)}

    ws_overview.append(overview_headers)
    for d in docs:
        fields = d.get("fields") or {}
        field_vals = []
        for offset, fk in enumerate(all_field_keys, len(base_headers) + 1):
            raw_v = fields.get(fk, "")
            field_vals.append(_parse_vnd_amount(raw_v) if offset in overview_money_cols else str(raw_v))
        ws_overview.append([
            d.get("id", ""),
            d.get("title", ""),
            d.get("doc_status", "Hợp lệ"),
            d.get("filename", ""),
            MODE_LABELS.get(d.get("doc_mode", ""), d.get("doc_mode", "")),
            d.get("model_used", ""),
            d.get("created_at", ""),
            d.get("summary", ""),
            *field_vals,
        ])
    _apply_money_format(ws_overview, overview_money_cols)
    _style_sheet(ws_overview)

    ws_items = wb.create_sheet(title="Chi tiết")
    all_item_keys: list[str] = []
    for d in docs:
        for it in d.get("items") or []:
            for k in it.keys():
                if k not in all_item_keys:
                    all_item_keys.append(k)

    if all_item_keys:
        item_headers = ["ID Tài liệu", "Tiêu đề tài liệu", *all_item_keys]
        item_money_cols = {idx for idx, h in enumerate(item_headers, 1) if _MONEY_COL_RE.search(h)}
        ws_items.append(item_headers)
        for d in docs:
            for it in d.get("items") or []:
                vals = [
                    _parse_vnd_amount(it.get(k, "")) if idx in item_money_cols else str(it.get(k, ""))
                    for idx, k in enumerate(all_item_keys, 3)
                ]
                ws_items.append([d.get("id", ""), d.get("title", ""), *vals])
        _apply_money_format(ws_items, item_money_cols)
    else:
        ws_items.append(["Thông báo"])
        ws_items.append(["Chưa có dữ liệu chi tiết nào."])
    _style_sheet(ws_items)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
