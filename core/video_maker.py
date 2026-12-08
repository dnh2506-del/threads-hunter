"""Dựng video dọc 9:16 (1080x1920) từ voice-over edge-tts + slide Pillow + ffmpeg (imageio-ffmpeg).

Mọi hàm ở đây là đồng bộ (blocking) trừ `synthesize_voice`; hãy gọi qua asyncio.to_thread
để không làm treo Dashboard.
"""

import os
import re
import shutil
import subprocess
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
VIDEOS_DIR = BASE_DIR / "static" / "videos"

VIDEO_W, VIDEO_H = 1080, 1920
VOICES = {
    "female": "vi-VN-HoaiMyNeural",
    "male": "vi-VN-NamMinhNeural",
}

FONT_REGULAR = r"C:\Windows\Fonts\segoeui.ttf"
FONT_BOLD = r"C:\Windows\Fonts\segoeuib.ttf"
FONT_FALLBACK = r"C:\Windows\Fonts\arial.ttf"

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"(?<!\w)#\w+", re.UNICODE)
_MARKDOWN_RE = re.compile(r"[*#`_]+")
_JUNK_RE = re.compile("[\uFFFC\uFFFD\u25A1\uE000-\uF8FF\uFE0F\u200D]+")
# Chỉ giữ chữ cái Unicode, khoảng trắng và dấu câu chuẩn -> loại bỏ toàn bộ Emoji/ký tự lạ.
_CANVAS_DISALLOWED_RE = re.compile(r"[^\w\s.,!?\-\u2013:;()\"\u201C\u201D'\u2018\u2019/%]", re.UNICODE)


def clean_for_tts(text: str) -> str:
    """Làm sạch văn bản để edge-tts đọc mượt: bỏ URL, hashtag, Markdown, xuống dòng -> dấu chấm."""
    text = unicodedata.normalize("NFC", text or "")
    text = _URL_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _MARKDOWN_RE.sub(" ", text)
    text = _JUNK_RE.sub("", text)
    text = _CANVAS_DISALLOWED_RE.sub(" ", text)
    text = re.sub(r"\s*[\r\n]+\s*", ". ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"([.!?,;:])(\s*\1)+", r"\1", text)
    text = re.sub(r"\.\s*([!?])", r"\1", text)
    return text.strip(" .\t") + "." if text.strip(" .\t") else ""


def clean_for_canvas(text: str) -> str:
    """Làm sạch văn bản để vẽ lên ảnh: NFC, chỉ giữ chữ cái, khoảng trắng và dấu câu chuẩn."""
    text = unicodedata.normalize("NFC", text or "")
    text = _JUNK_RE.sub("", text)
    text = _CANVAS_DISALLOWED_RE.sub("", text)
    text = text.replace("_", "")
    return re.sub(r"\s+", " ", text).strip()


def get_ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )


def probe_audio_duration(audio_path: Path) -> float:
    """Đo chính xác thời lượng file audio bằng `ffmpeg.exe -i`."""
    proc = _run([get_ffmpeg_exe(), "-hide_banner", "-i", str(audio_path)], timeout=60)
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", (proc.stderr or "") + (proc.stdout or ""))
    if not match:
        raise RuntimeError("Không đọc được thời lượng file âm thanh.")
    h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
    duration = h * 3600 + m * 60 + s
    if duration <= 0:
        raise RuntimeError("File âm thanh rỗng.")
    return duration


async def synthesize_voice(text: str, voice_key: str, audio_path: Path) -> None:
    import edge_tts

    voice = VOICES.get(voice_key, VOICES["female"])
    clean = clean_for_tts(text)
    if not clean:
        raise ValueError("Kịch bản rỗng sau khi làm sạch, không thể tạo giọng đọc.")
    await edge_tts.Communicate(clean, voice).save(str(audio_path))


def _load_font(bold: bool, size: int) -> Any:
    from PIL import ImageFont

    for path in ((FONT_BOLD if bold else FONT_REGULAR), FONT_FALLBACK):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _wrap_text(draw: Any, text: str, font: Any, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def render_slide(text: str, index: int, total: int, out_path: Path) -> None:
    """Vẽ 1 slide 1080x1920: nền tối Linear, tiêu đề to căn giữa, tự word-wrap."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (VIDEO_W, VIDEO_H), (9, 9, 11))
    draw = ImageDraw.Draw(img)

    # Dải sáng nhẹ phía trên để tạo chiều sâu.
    for y in range(0, 700):
        shade = int(24 * (1 - y / 700))
        draw.line([(0, y), (VIDEO_W, y)], fill=(9 + shade, 9 + shade, 11 + shade + 6))

    title = clean_for_canvas(text) or " "
    max_width = VIDEO_W - 160
    max_height = 1100
    size = 104
    while True:
        font = _load_font(True, size)
        lines = _wrap_text(draw, title, font, max_width)
        line_h = int(size * 1.28)
        if (len(lines) * line_h <= max_height and all(draw.textlength(l, font=font) <= max_width for l in lines)) or size <= 48:
            break
        size -= 4

    block_h = len(lines) * line_h
    y = (VIDEO_H - block_h) // 2
    for line in lines:
        w = draw.textlength(line, font=font)
        draw.text(((VIDEO_W - w) / 2, y), line, font=font, fill=(250, 250, 250))
        y += line_h

    # Chỉ báo tiến trình (các chấm) + thương hiệu nhỏ phía dưới.
    dot_r, gap = 9, 34
    total_w = total * dot_r * 2 + (total - 1) * (gap - dot_r * 2)
    x0 = (VIDEO_W - total_w) / 2
    for i in range(total):
        cx = x0 + i * gap + dot_r
        color = (250, 250, 250) if i == index else (63, 63, 70)
        draw.ellipse([cx - dot_r, 1620 - dot_r, cx + dot_r, 1620 + dot_r], fill=color)

    brand_font = _load_font(False, 34)
    brand = "Threads Hunter"
    bw = draw.textlength(brand, font=brand_font)
    draw.text(((VIDEO_W - bw) / 2, 1700), brand, font=brand_font, fill=(113, 113, 122))

    img.save(out_path, format="PNG")


def _concat_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace("'", r"'\''")


def build_video_file(
    audio_path: Path, slides: list[str], work_dir: Path, output_path: Path
) -> float:
    """Vẽ slide + ghép video bằng ffmpeg. Trả về thời lượng (giây). Gọi trong asyncio.to_thread."""
    if not slides:
        raise ValueError("Không có slide để dựng video.")
    duration = probe_audio_duration(audio_path)
    per_slide = duration / len(slides)

    png_paths: list[Path] = []
    for i, text in enumerate(slides):
        p = work_dir / f"slide_{i}.png"
        render_slide(text, i, len(slides), p)
        png_paths.append(p)

    list_path = work_dir / "list.txt"
    with open(list_path, "w", encoding="utf-8", newline="\n") as fh:
        for p in png_paths:
            fh.write(f"file '{_concat_path(p)}'\n")
            fh.write(f"duration {per_slide:.3f}\n")
        # Quirk của ffmpeg concat: lặp lại file cuối (không có duration) để slide cuối không bị cắt.
        fh.write(f"file '{_concat_path(png_paths[-1])}'\n")

    cmd = [
        get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-i", str(audio_path),
        "-vf", "fps=25,format=yuv420p",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-movflags", "+faststart",
        str(output_path),
    ]
    proc = _run(cmd, timeout=600)
    if proc.returncode != 0 or not output_path.exists():
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("ffmpeg dựng video thất bại: " + " | ".join(tail)[:300])
    return duration


async def make_video(slides: list[str], voice_script: str, voice_key: str) -> dict[str, Any]:
    """Quy trình đầy đủ: TTS (async) -> vẽ slide + ghép video (to_thread) -> dọn file tạm."""
    import asyncio

    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    short_id = uuid.uuid4().hex[:8]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"vid_{stamp}_{short_id}.mp4"
    output_path = VIDEOS_DIR / filename
    work_dir = VIDEOS_DIR / f"tmp_{short_id}"
    work_dir.mkdir(parents=True, exist_ok=True)
    audio_path = work_dir / "voice.mp3"

    try:
        await synthesize_voice(voice_script, voice_key, audio_path)
        duration = await asyncio.to_thread(build_video_file, audio_path, slides, work_dir, output_path)
    except Exception:
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    return {"filename": filename, "duration": round(duration, 1)}


def clear_video_files() -> int:
    """Xóa mọi file trong static/videos/ (giữ nguyên thư mục gốc và .gitkeep, bỏ qua file đang bị khóa)."""
    removed = 0
    if not VIDEOS_DIR.exists():
        return 0
    for item in VIDEOS_DIR.iterdir():
        if item.name == ".gitkeep":
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink()
                removed += 1
        except PermissionError:
            pass
        except OSError:
            pass
    return removed


def safe_video_path(filename: str) -> Path | None:
    name = os.path.basename(filename or "")
    if not name or name != filename or not name.lower().endswith(".mp4"):
        return None
    path = VIDEOS_DIR / name
    return path if path.is_file() else None
