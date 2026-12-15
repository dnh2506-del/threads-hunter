"""AI Web-Motion Studio v2: AI đạo diễn (3-12 cảnh) -> TTS 6 persona -> HTML motion (9 layout) -> Playwright Video -> FFmpeg.

Các hàm đồng bộ (blocking) phải được gọi qua asyncio.to_thread để không làm treo Uvicorn Event Loop.
"""

from __future__ import annotations

import asyncio
import html
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import unicodedata
import uuid
import wave
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from dotenv import load_dotenv
from PIL import Image, ImageOps

from core.motion_templates import (
    BACKDROPS,
    CARD_STYLES,
    DEFAULT_THEME,
    DEVICE_SCALE,
    GLOW_MODES,
    LAYOUT_LABELS,
    LAYOUTS,
    MODES,
    OUTRO_STYLES,
    STANDARD_LAYOUTS,
    THEMES,
    UPLOADS_DIR,
    VIEWPORT_H,
    VIEWPORT_W,
    build_timeline_html,
    sanitize_custom_colors,
    strip_before_after_prefix,
)

BASE_DIR = Path(__file__).resolve().parent.parent
VIDEOS_DIR = BASE_DIR / "static" / "videos"

SCENE_GAP_SEC = 0.25
MAX_INPUT_CHARS = 3000
MAX_URL_CONTEXT_CHARS = 1500
MIN_SCENES, MAX_SCENES = 3, 12
REVISE_MIN_SCENES, REVISE_MAX_SCENES = 3, 12
MAX_PRODUCT_IMAGES = 3
MAX_PRODUCT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_PRODUCT_IMAGE_PIXELS = 90_000_000
MAX_PRODUCT_IMAGE_DIM = 900
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

_URL_MAX_BYTES = 600_000
_URL_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NON_BMP_RE = re.compile(r"[\U00010000-\U0010FFFF]")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

_SEMAPHORE_TIMEOUT_SEC = 15
_BUSY_ERROR_MSG = "Hệ thống đang bận dựng video khác, vui lòng thử lại sau giây lát."
_PLAYWRIGHT_SEMAPHORE = threading.Semaphore(1)
_FFMPEG_SEMAPHORE = threading.Semaphore(2)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_WORK_DIRS: set[Path] = set()
_ACTIVE_UPLOADS: set[str] = set()

_AI_COOLDOWN_LOCK = threading.Lock()
_AI_MODEL_COOLDOWNS: dict[str, float] = {}
_AI_CHAIN_BUDGET_SEC = 60.0
_AI_429_MINUTE_COOLDOWN_SEC = 45.0
_AI_429_DAY_COOLDOWN_SEC = 600.0
_MAX_REVISE_BOARD_JSON_CHARS = 20_000
_MONTAGE_DEADLINE_SEC = 900.0

# ---------------------------------------------------------------- Persona giọng đọc
PERSONAS: dict[str, dict[str, str]] = {
    "nu_review": {"voice": "vi-VN-HoaiMyNeural", "rate": "+15%", "pitch": "+2Hz", "label": "Nữ — Review Nhanh"},
    "nu_ke_chuyen": {"voice": "vi-VN-HoaiMyNeural", "rate": "+0%", "pitch": "+0Hz", "label": "Nữ — Kể chuyện"},
    "nu_diu_dang": {"voice": "vi-VN-HoaiMyNeural", "rate": "-5%", "pitch": "-2Hz", "label": "Nữ — Dịu dàng"},
    "nam_tech": {"voice": "vi-VN-NamMinhNeural", "rate": "+15%", "pitch": "+0Hz", "label": "Nam — Tech Tốc độ"},
    "nam_podcast": {"voice": "vi-VN-NamMinhNeural", "rate": "-5%", "pitch": "-4Hz", "label": "Nam — Podcast Trầm ấm"},
    "nam_nang_luong": {"voice": "vi-VN-NamMinhNeural", "rate": "+10%", "pitch": "+3Hz", "label": "Nam — Năng lượng"},
}
DEFAULT_PERSONA = "nu_ke_chuyen"
# Tương thích ngược: khóa cũ (female/male) hoặc tên voice edge-tts trực tiếp.
LEGACY_VOICES = {
    "female": "nu_ke_chuyen",
    "male": "nam_podcast",
    "vi-VN-HoaiMyNeural": "nu_ke_chuyen",
    "vi-VN-NamMinhNeural": "nam_podcast",
}


def resolve_persona(key: str | None) -> tuple[str, dict[str, str]]:
    key = (key or "").strip()
    key = LEGACY_VOICES.get(key, key)
    if key not in PERSONAS:
        key = DEFAULT_PERSONA
    return key, PERSONAS[key]


def normalize_theme(theme: str | None) -> str | None:
    t = "-".join((theme or "").strip().lower().replace("_", " ").replace("-", " ").split())
    return t if t in THEMES else None


# ---------------------------------------------------------------- Làm sạch văn bản
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"(?<!\w)#\w+", re.UNICODE)
_MARKDOWN_RE = re.compile(r"[*#`_~]+")
_JUNK_RE = re.compile("[\uFFFC\uFFFD\u25A1\uE000-\uF8FF\uFE0F\u200D]+")
_TTS_DISALLOWED_RE = re.compile(r"[^\w\s.,!?\-\u2013:;()\"\u201C\u201D'\u2018\u2019/%]", re.UNICODE)
_CJK_RE = re.compile("[\u3400-\u9FFF\uF900-\uFAFF\u3040-\u30FF\uAC00-\uD7AF]")


def clean_for_tts(text: str) -> str:
    """Làm sạch văn bản cho TTS: bỏ URL, hashtag, Markdown, HTML entity thô, ký tự lạ."""
    text = html.unescape(html.unescape(text or ""))
    text = unicodedata.normalize("NFC", text)
    text = _URL_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = text.replace("&", " và ")
    text = _MARKDOWN_RE.sub(" ", text)
    text = _JUNK_RE.sub("", text)
    text = _TTS_DISALLOWED_RE.sub(" ", text)
    text = re.sub(r"\s*[\r\n]+\s*", ". ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"([.!?,;:])(\s*\1)+", r"\1", text)
    text = re.sub(r"\.\s*([!?])", r"\1", text)
    core = text.strip(" .\t")
    return core + "." if core else ""


def clean_for_display(text: str, limit: int = 200) -> str:
    """Văn bản hiển thị: giải mã entity, bỏ markdown/URL/hashtag; DOM escape do `textContent` đảm nhiệm."""
    text = html.unescape(html.unescape(text or ""))
    text = unicodedata.normalize("NFC", text)
    text = _URL_RE.sub(" ", text)
    text = _HASHTAG_RE.sub(" ", text)
    text = _MARKDOWN_RE.sub(" ", text)
    text = _JUNK_RE.sub("", text)
    return " ".join(text.split())[:limit]


# ---------------------------------------------------------------- FFmpeg
def get_ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return shutil.which("ffmpeg") or "ffmpeg"


def _run(
    cmd: list[str],
    timeout: int = 300,
    cwd: Path | str | None = None,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"FFmpeg xử lý quá thời gian cho phép ({timeout}s).") from exc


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


def _concat_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace("'", r"'\''")


# ---------------------------------------------------------------- Từ điển phiên âm TTS (chỉ dùng cho giọng đọc, giữ nguyên phụ đề)
_TTS_PRON_EXACT: dict[str, str] = {
    "AI": "ây ai",
    "KOL": "kây ô eo",
    "KOC": "kây ô xi",
    "CEO": "xi i ô",
    "PR": "pi a",
    "UI": "iu ai",
    "UX": "iu ích",
    "COD": "xê ô đê",
    "SPF": "ét pi ép",
    "UV": "iu vi",
    "PC": "pi xi",
    "QR": "quy a",
}

_TTS_PRON_ICASE: dict[str, str] = {
    "freeship xtra": "phờ ri síp ích tra",
    "freeship": "phờ ri síp",
    "pre-order": "pờ rì o đờ",
    "order": "o đờ",
    "oversize": "ô vờ sai",
    "freesize": "phờ ri sai",
    "size": "sai",
    "topping": "tóp ping",
    "combo": "com bô",
    "voucher": "vâu chơ",
    "review": "rì viu",
    "chill": "chiu",
    "pastel": "pát teo",
    "navy": "na vi",
    "hotline": "hót lai",
    "feedback": "phít bách",
    "online": "on lai",
    "flash sale": "phờ lát sêu",
    "big sale": "bíc sêu",
    "sale": "sêu",
    "hot deal": "hót điu",
    "deal": "điu",
    "shopping": "sóp ping",
    "shop": "sóp",
    "mall": "môn",
    "shipper": "síp pơ",
    "ship": "síp",
    "inbox": "in bóc",
    "check-in": "chếch in",
    "check": "chếch",
    "bill": "biu",
    "unboxing": "ưn bóc xing",
    "unbox": "ưn bóc",
    "fullbox": "phun bóc",
    "test": "tét",
    "link": "lin",
    "bio": "bai ô",
    "restock": "rì sờ tóc",
    "sold out": "sâu ao",
    "cashback": "cát bách",
    "discount": "đít cao",
    "code": "cốt",
    "best seller": "bét seo lơ",
    "must have": "mớt hép",
    "form": "phom",
    "outfit": "ao phít",
    "style": "sờ tai",
    "mix": "mích",
    "match": "mát",
    "basic": "bây sích",
    "vintage": "vin tệch",
    "retro": "rề trô",
    "local brand": "lô cồ bờ ren",
    "brand": "bờ ren",
    "layout": "lây ao",
    "concept": "con sép",
    "tone": "tông",
    "vibe": "vai",
    "makeup": "mếch cắp",
    "skincare": "sờ kin ke",
    "routine": "rù tin",
    "serum": "sê rum",
    "toner": "tôn nờ",
    "cushion": "cu sần",
    "glossy": "gờ lót xi",
    "beige": "be",
    "nude": "nút",
    "neon": "nê ông",
    "unisex": "iu ni sếch",
    "menu": "mê nu",
    "buffet": "búp phê",
    "set": "sét",
    "decor": "đề co",
    "view": "viu",
    "takeaway": "tếch ơ guây",
    "signature": "sích nây chờ",
    "matcha": "mát cha",
    "latte": "lát tê",
    "espresso": "ét pờ rét sô",
    "cheese": "chi",
    "cream": "cờ rim",
    "sauce": "sốt",
    "healthy": "heo thi",
    "eat clean": "ít cờ lin",
    "detox": "đề tốc",
    "homestay": "hôm sờ tây",
    "resort": "rì sọt",
    "camping": "cam pinh",
    "healing": "hiu linh",
    "weekend": "guých kừn",
    "viral": "vai rồ",
    "hot trend": "hót tren",
    "trending": "tren đing",
    "trend": "tren",
    "video": "vi đê ô",
    "clip": "cờ líp",
    "livestream": "lai sờ chim",
    "content": "con ten",
    "creator": "cờ rì ây tờ",
    "idol": "ai đồ",
    "follow": "pho lâu",
    "like": "lai",
    "share": "se",
    "comment": "còm men",
    "story": "sờ to ri",
    "reel": "riu",
    "post": "pốt",
    "caption": "cáp sần",
    "website": "guép sai",
    "web": "guép",
    "app": "áp",
    "tool": "tun",
    "auto": "au tô",
    "setup": "sét ắp",
    "update": "ắp đết",
    "upgrade": "ắp gờ rết",
    "premium": "pờ rì mi um",
    "pro": "pờ rồ",
    "free": "phờ ri",
    "tips": "típ",
    "tip": "típ",
    "hack": "hách",
    "fix": "phích",
    "dashboard": "đát boa",
    "data": "đa ta",
    "file": "phai",
    "folder": "phôu đờ",
    "marketing": "ma két ting",
    "wifi": "quây phai",
    "full hd": "phun hát đê",
    "full-hd": "phun hát đê",
    "fhd": "ép hát đê",
    "fps": "ép pê ét",
    "mp4": "em pê bốn",
    "3d": "ba đê",
    "2d": "hai đê",
    "4k": "bốn ca",
    "hd": "hát đê",
}

_TTS_PRON_EXACT_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(k) for k in sorted(_TTS_PRON_EXACT, key=len, reverse=True))
    + r")(?!\w)"
)
_TTS_PRON_ICASE_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(
        re.escape(k).replace(r"\ ", r"\s+")
        for k in sorted(_TTS_PRON_ICASE, key=len, reverse=True)
    )
    + r")(?!\w)",
    re.IGNORECASE,
)


def normalize_tts_pronunciation(text: str) -> str:
    """Phiên âm từ tiếng Anh/từ viết tắt phổ biến sang âm đọc tiếng Việt tự nhiên cho TTS."""
    if not text:
        return ""
    out = _TTS_PRON_EXACT_RE.sub(lambda m: _TTS_PRON_EXACT[m.group(0)], text)
    out = _TTS_PRON_ICASE_RE.sub(
        lambda m: _TTS_PRON_ICASE[" ".join(m.group(0).lower().split())],
        out,
    )
    return out


# ---------------------------------------------------------------- TTS 2 tầng
_EDGE_RETRY_DELAYS = (0.5, 1.2, 2.5)
_TTS_CONCURRENCY = 2
_TTS_SPACING_SEC = 0.15


async def _edge_tts_save(text: str, persona: dict[str, str], out: Path) -> None:
    import edge_tts

    last: Exception | None = None
    for attempt in range(len(_EDGE_RETRY_DELAYS) + 1):  # 1 lần gọi đầu + 3 lần thử lại tăng dần (0.5s, 1.2s, 2.5s)
        try:
            comm = edge_tts.Communicate(text, persona["voice"], rate=persona["rate"], pitch=persona["pitch"])
            await asyncio.wait_for(comm.save(str(out)), timeout=30)
            if out.exists() and out.stat().st_size > 0:
                return
            raise RuntimeError("edge-tts trả về file rỗng")
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < len(_EDGE_RETRY_DELAYS):
                await asyncio.sleep(_EDGE_RETRY_DELAYS[attempt])
    raise RuntimeError(f"edge-tts thất bại: {type(last).__name__}")


def _gtts_save_sync(text: str, out: Path) -> None:
    from gtts import gTTS

    gTTS(text=text, lang="vi").save(str(out))


async def synthesize_scene(text: str, persona: dict[str, str], out: Path) -> str:
    """Tầng 1 edge-tts, tầng 2 gTTS. Trả về tên engine đã dùng."""
    clean = clean_for_tts(text)
    if not clean:
        raise ValueError("Lời thoại rỗng sau khi làm sạch, không thể tạo giọng đọc.")
    spoken = normalize_tts_pronunciation(clean)
    try:
        await _edge_tts_save(spoken, persona, out)
        return "edge-tts"
    except Exception:  # noqa: BLE001
        pass
    last: Exception | None = None
    for _ in range(2):
        try:
            await asyncio.to_thread(_gtts_save_sync, spoken, out)
            if out.exists() and out.stat().st_size > 0:
                return "gTTS"
        except Exception as exc:  # noqa: BLE001
            last = exc
            await asyncio.sleep(0.8)
    raise RuntimeError(f"Cả edge-tts và gTTS đều lỗi ({type(last).__name__}). Kiểm tra kết nối mạng.")


def build_master_audio(scene_mp3s: list[Path], work_dir: Path) -> tuple[Path, list[int]]:
    """Đệm 0.25s sau mỗi cảnh (WAV PCM -> độ dài chính xác từng mẫu), nối thành master_audio.mp3.

    Trả về (đường dẫn master, [d0, d1, ...] ms) với d_i = thời lượng cảnh i + khoảng nghỉ.
    """
    ffmpeg = get_ffmpeg_exe()
    wavs: list[Path] = []
    durations: list[int] = []
    for i, mp3 in enumerate(scene_mp3s):
        probe_audio_duration(mp3)  # kiểm tra file hợp lệ bằng ffmpeg.exe
        wav = work_dir / f"pad_{i}.wav"
        proc = _run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp3),
                "-af", f"apad=pad_dur={SCENE_GAP_SEC}", "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", str(wav),
            ],
            timeout=120,
        )
        if proc.returncode != 0 or not wav.exists():
            raise RuntimeError("ffmpeg đệm khoảng nghỉ thất bại: " + (proc.stderr or "").strip()[-200:])
        with wave.open(str(wav), "rb") as wf:
            sec = wf.getnframes() / float(wf.getframerate())
        wavs.append(wav)
        durations.append(max(500, int(round(sec * 1000))))

    list_path = work_dir / "audio_list.txt"
    with open(list_path, "w", encoding="utf-8", newline="\n") as fh:
        for w in wavs:
            fh.write(f"file '{_concat_path(w)}'\n")
    master = work_dir / "master_audio.mp3"
    proc = _run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
            "-i", str(list_path), "-c:a", "libmp3lame", "-b:a", "128k", str(master),
        ],
        timeout=180,
    )
    if proc.returncode != 0 or not master.exists():
        raise RuntimeError("ffmpeg nối audio thất bại: " + (proc.stderr or "").strip()[-200:])
    return master, durations


# ---------------------------------------------------------------- Playwright + ghép MP4
def record_timeline(html_path: Path, temp_dir: Path, total_ms: int) -> tuple[Path, float]:
    """Quay timeline.html bằng Playwright (sync). Gọi trong asyncio.to_thread. Trả về (webm, trim_offset)."""
    from playwright.sync_api import sync_playwright

    if not _PLAYWRIGHT_SEMAPHORE.acquire(timeout=_SEMAPHORE_TIMEOUT_SEC):
        raise RuntimeError(_BUSY_ERROR_MSG)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            video_path: Path | None = None
            try:
                context = browser.new_context(
                    viewport={"width": 720, "height": 1280},
                    device_scale_factor=1,
                    record_video_dir=str(temp_dir),
                    record_video_size={"width": 720, "height": 1280},
                )
                timeout_ms = max(120000, int(total_ms) + 30000)
                context.set_default_timeout(timeout_ms)
                page = context.new_page()
                t0 = time.monotonic()
                page.set_default_timeout(timeout_ms)
                page.goto(html_path.resolve().as_uri(), wait_until="load")
                page.wait_for_function("window.__ready === true", timeout=15000)
                page.evaluate("document.fonts.ready.then(() => true)")
                t_start = time.monotonic()
                page.evaluate("window.__startTimeline()")
                trim_offset = max(0.0, t_start - t0)
                page.wait_for_timeout(total_ms + 300)
                if page.video:
                    video_path = Path(page.video.path())
                context.close()
            finally:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass
        if video_path is None or not video_path.exists():
            found = sorted(temp_dir.glob("*.webm"), key=lambda p: p.stat().st_mtime)
            if not found:
                raise RuntimeError("Playwright không tạo được file video.")
            video_path = found[-1]
        return video_path, trim_offset
    finally:
        _PLAYWRIGHT_SEMAPHORE.release()


def mux_video(webm: Path, master_audio: Path, trim_offset: float, output_path: Path) -> None:
    if not _FFMPEG_SEMAPHORE.acquire(timeout=_SEMAPHORE_TIMEOUT_SEC):
        raise RuntimeError(_BUSY_ERROR_MSG)
    try:
        cmd = [
            get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{trim_offset:.3f}", "-i", str(webm),
            "-i", str(master_audio),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart",
            str(output_path),
        ]
        proc = _run(cmd, timeout=900)
        if proc.returncode != 0 or not output_path.exists():
            tail = (proc.stderr or "").strip().splitlines()[-3:]
            raise RuntimeError("ffmpeg ghép video thất bại: " + " | ".join(tail)[:300])
    finally:
        _FFMPEG_SEMAPHORE.release()


def _register_active_work_dir(work_dir: Path) -> Path:
    resolved = Path(work_dir).resolve()
    with _ACTIVE_LOCK:
        _ACTIVE_WORK_DIRS.add(resolved)
    return resolved


def _unregister_active_work_dir(work_dir: Path) -> None:
    resolved = Path(work_dir).resolve()
    with _ACTIVE_LOCK:
        _ACTIVE_WORK_DIRS.discard(resolved)


def _register_active_uploads(names: list[str] | None) -> list[str]:
    clean = [os.path.basename(str(n).strip()) for n in (names or []) if str(n or "").strip()]
    if clean:
        with _ACTIVE_LOCK:
            _ACTIVE_UPLOADS.update(clean)
    return clean


def _unregister_active_uploads(names: list[str]) -> None:
    if names:
        with _ACTIVE_LOCK:
            _ACTIVE_UPLOADS.difference_update(names)


def _cleanup_dir(work_dir: Path) -> None:
    if work_dir.exists():
        for f in list(work_dir.iterdir()):
            try:
                if f.is_dir():
                    shutil.rmtree(f)
                else:
                    f.unlink()
            except (PermissionError, OSError) as exc:
                print(f"[Video Studio] Cảnh báo: không xóa được '{f}': {exc}", flush=True)
    try:
        if work_dir.exists():
            shutil.rmtree(work_dir)
    except (PermissionError, OSError) as exc:
        print(f"[Video Studio] Cảnh báo: không xóa được '{work_dir}': {exc}", flush=True)


def _cleanup_orphan_temp_dirs(max_age_sec: float = 7200.0) -> int:
    """Dọn các thư mục tạm `tmp_*` mồ côi quá 2 giờ trong VIDEOS_DIR (bỏ qua thư mục đang chạy)."""
    if not VIDEOS_DIR.exists():
        return 0
    with _ACTIVE_LOCK:
        active_dirs = {Path(p).resolve() for p in _ACTIVE_WORK_DIRS}
    now = time.time()
    cleaned = 0
    for item in list(VIDEOS_DIR.iterdir()):
        if not item.is_dir() or not item.name.startswith("tmp_"):
            continue
        try:
            if item.resolve() in active_dirs:
                continue
            age = now - item.stat().st_mtime
        except OSError:
            continue
        if age > max_age_sec:
            _cleanup_dir(item)
            cleaned += 1
    return cleaned


async def render_storyboard(storyboard: dict[str, Any], persona_key: str) -> dict[str, Any]:
    """TTS song song từng cảnh -> master audio -> quay Playwright -> ghép MP4. Trả về filename + duration."""
    scenes = storyboard["scenes"]
    _, persona = resolve_persona(persona_key)
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_orphan_temp_dirs()
    short_id = uuid.uuid4().hex[:8]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"vid_{stamp}_{short_id}.mp4"
    output_path = VIDEOS_DIR / filename
    work_dir = (VIDEOS_DIR / f"tmp_{short_id}").resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    _register_active_work_dir(work_dir)
    active_uploads = _register_active_uploads(storyboard.get("product_images"))

    try:
        mp3s = [work_dir / f"scene_{i}.mp3" for i in range(len(scenes))]
        sem = asyncio.Semaphore(_TTS_CONCURRENCY)
        pace_lock = asyncio.Lock()
        last_call = 0.0

        async def one(i: int) -> str:
            nonlocal last_call
            async with sem:
                async with pace_lock:
                    now = time.monotonic()
                    wait = _TTS_SPACING_SEC - (now - last_call)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    last_call = time.monotonic()
                text = scenes[i].get("voice") or scenes[i].get("headline") or ""
                return await synthesize_scene(text, persona, mp3s[i])

        tasks = [asyncio.create_task(one(i)) for i in range(len(scenes))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        master, durations = await asyncio.to_thread(build_master_audio, mp3s, work_dir)

        html_path = work_dir / "timeline.html"
        html_path.write_text(build_timeline_html(storyboard, durations), encoding="utf-8")
        total_ms = sum(durations)

        webm, trim_offset = await asyncio.to_thread(record_timeline, html_path, work_dir, total_ms)
        await asyncio.to_thread(mux_video, webm, master, trim_offset, output_path)
    except Exception:
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            _cleanup_dir(work_dir)
        finally:
            _unregister_active_work_dir(work_dir)
            _unregister_active_uploads(active_uploads)

    return {"filename": filename, "duration": round(total_ms / 1000, 1)}


# ---------------------------------------------------------------- Đọc URL
_URL_FIND_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_url(text: str) -> str | None:
    m = _URL_FIND_RE.search(text or "")
    return m.group(0).rstrip(".,;)]}") if m else None


def _is_public_host(host: str) -> bool:
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
        if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
            return False
    return True


def _validate_fetch_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or "\\" in raw or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        raise ValueError("URL không hợp lệ hoặc trỏ tới địa chỉ nội bộ.")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https") or "@" in parsed.netloc:
        raise ValueError("URL không hợp lệ hoặc trỏ tới địa chỉ nội bộ.")
    host = parsed.hostname or ""
    if not host or not _is_public_host(host):
        raise ValueError("URL không hợp lệ hoặc trỏ tới địa chỉ nội bộ.")
    return raw


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.desc = ""
        self.headings: list[str] = []
        self._skip = 0
        self._tag = ""
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag == "meta":
            d = {k.lower(): (v or "") for k, v in attrs}
            if d.get("name", "").lower() in ("description", "og:description") or d.get("property", "").lower() == "og:description":
                self.desc = self.desc or d.get("content", "")
        elif tag in ("title", "h1", "h2", "h3") and not self._skip:
            self._tag, self._buf = tag, []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "svg"):
            self._skip = max(0, self._skip - 1)
        elif tag == self._tag:
            txt = " ".join("".join(self._buf).split())
            if txt:
                if tag == "title":
                    self.title = self.title or txt
                elif len(self.headings) < 12:
                    self.headings.append(txt)
            self._tag, self._buf = "", []

    def handle_data(self, data: str) -> None:
        if self._tag and not self._skip:
            self._buf.append(data)


def fetch_url_context(url: str) -> str:
    """Tải nhanh HTML (stream <= 600KB, tối đa 3 redirect an toàn) -> title, headings, meta description."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; MotionStudioBot/1.0)", "Accept": "text/html,*/*;q=0.5"}
    current_url = url
    raw_bytes = b""
    encoding = "utf-8"

    for hop in range(_URL_MAX_REDIRECTS + 1):
        current_url = _validate_fetch_url(current_url)
        resp = requests.get(
            current_url,
            stream=True,
            allow_redirects=False,
            timeout=(5, 8),
            headers=headers,
        )
        try:
            if resp.status_code in _REDIRECT_STATUSES:
                if hop >= _URL_MAX_REDIRECTS:
                    raise ValueError("Quá nhiều lần chuyển hướng URL.")
                loc = ""
                for k, v in (resp.headers or {}).items():
                    if str(k).lower() == "location":
                        loc = str(v or "").strip()
                        break
                if not loc:
                    raise ValueError("URL chuyển hướng không hợp lệ.")
                current_url = urljoin(current_url, loc)
                continue

            resp.raise_for_status()
            encoding = resp.encoding or "utf-8"
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                remaining = _URL_MAX_BYTES - len(buf)
                if remaining <= 0:
                    break
                buf.extend(chunk[:remaining])
                if len(buf) >= _URL_MAX_BYTES:
                    break
            raw_bytes = bytes(buf)
            break
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()

    raw = raw_bytes.decode(encoding, errors="ignore")
    parser = _PageParser()
    parser.feed(raw)
    parts = []
    if parser.title:
        parts.append(f"Tiêu đề: {parser.title}")
    if parser.desc:
        parts.append(f"Mô tả: {' '.join(parser.desc.split())}")
    if parser.headings:
        parts.append("Các đề mục: " + " | ".join(parser.headings))
    return "\n".join(parts)[:MAX_URL_CONTEXT_CHARS]


# ---------------------------------------------------------------- Ảnh sản phẩm (static/uploads/)
def safe_upload_path(filename: str) -> Path | None:
    raw = str(filename or "").strip()
    name = os.path.basename(raw)
    if not name or name != raw or not name.startswith("prod_"):
        return None
    if Path(name).suffix.lower() not in ALLOWED_IMAGE_EXTS:
        return None
    path = UPLOADS_DIR / name
    return path if path.is_file() else None


def sanitize_product_images(filenames: Any) -> list[str]:
    if not isinstance(filenames, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in filenames:
        name = os.path.basename(str(item or "").strip())
        if not name or name in seen:
            continue
        if safe_upload_path(name):
            out.append(name)
            seen.add(name)
            if len(out) >= MAX_PRODUCT_IMAGES:
                break
    return out


def save_product_image(file_bytes: bytes, original_filename: str) -> str:
    """Kiểm tra định dạng/dung lượng (<=5MB), resize cạnh dài <=900px, giữ kênh RGBA nếu PNG/WEBP trong suốt."""
    if not file_bytes:
        raise ValueError("File ảnh rỗng.")
    if len(file_bytes) > MAX_PRODUCT_IMAGE_BYTES:
        raise ValueError("Ảnh vượt quá giới hạn 5 MB mỗi tệp.")
    ext = Path(os.path.basename(original_filename or "")).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise ValueError("Chỉ hỗ trợ ảnh định dạng .png, .jpg, .jpeg, .webp.")

    try:
        with Image.open(io.BytesIO(file_bytes)) as raw_im:
            fmt = (raw_im.format or "").upper()
            if fmt not in ("PNG", "JPEG", "WEBP"):
                raise ValueError("Nội dung tệp không phải ảnh PNG/JPG/WEBP hợp lệ.")
            if raw_im.width * raw_im.height > MAX_PRODUCT_IMAGE_PIXELS:
                raise ValueError("Ảnh có độ phân giải quá lớn (vượt quá 90 triệu pixel).")
            im = ImageOps.exif_transpose(raw_im)
            if im.width * im.height > MAX_PRODUCT_IMAGE_PIXELS:
                raise ValueError("Ảnh có độ phân giải quá lớn (vượt quá 90 triệu pixel).")
            im.load()
    except Image.DecompressionBombError as exc:
        raise ValueError("Ảnh có độ phân giải quá lớn (vượt quá 90 triệu pixel).") from exc
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Không đọc được file ảnh sản phẩm.") from exc

    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    if max(im.size) > MAX_PRODUCT_IMAGE_DIM:
        im.thumbnail((MAX_PRODUCT_IMAGE_DIM, MAX_PRODUCT_IMAGE_DIM), Image.Resampling.LANCZOS)

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    uid = uuid.uuid4().hex[:12]

    if has_alpha or fmt == "PNG":
        out_name = f"prod_{uid}.png"
        out_path = UPLOADS_DIR / out_name
        save_im = im.convert("RGBA") if has_alpha else im.convert("RGB")
        save_im.save(out_path, format="PNG", optimize=True)
        return out_name

    out_name = f"prod_{uid}.jpg"
    out_path = UPLOADS_DIR / out_name
    im.convert("RGB").save(out_path, format="JPEG", quality=88, optimize=True)
    return out_name


# ---------------------------------------------------------------- Chuẩn hóa storyboard
def _words(text: str, n: int) -> str:
    return " ".join(clean_for_display(text, 400).split()[:n])


def _parse_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("false", "0", "no", "off"):
            return False
        if low in ("true", "1", "yes", "on"):
            return True
    return default


def sanitize_revision_history(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        req = " ".join(str(item.get("request") or "").split())[:300]
        note = " ".join(str(item.get("note") or "").split())[:200]
        ts = " ".join(str(item.get("timestamp") or "").split())[:40]
        if req or note:
            out.append({"request": req, "note": note, "timestamp": ts})
    return out[-30:]


def _clean_revision_note(raw: Any) -> str:
    note = clean_for_display(str(raw or ""), 180)
    return note.replace("\u2014", "-").replace("\u2013", "-").strip()


def normalize_storyboard(
    data: dict[str, Any],
    theme_override: str | None = None,
    max_scenes: int = MAX_SCENES,
    min_scenes: int = MIN_SCENES,
    fallback_theme: str = DEFAULT_THEME,
    product_images: list[str] | None = None,
    default_show_counter: bool = True,
    default_show_subtitle: bool = True,
    default_custom_colors: dict[str, str] | None = None,
    ensure_product_scene: bool = False,
    reject_cjk: bool = False,
) -> dict[str, Any]:
    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list):
        raise ValueError("Storyboard thiếu danh sách cảnh.")
    if reject_cjk:
        blob = json.dumps(data, ensure_ascii=False)
        if _CJK_RE.search(blob):
            raise ValueError("Storyboard lẫn chữ Hán.")

    valid_images = sanitize_product_images(
        product_images if product_images is not None else data.get("product_images")
    )
    allowed_layouts = LAYOUTS if valid_images else STANDARD_LAYOUTS
    top_outro = str(data.get("outro_style") or "").strip().lower()
    if top_outro not in OUTRO_STYLES:
        top_outro = ""

    scenes: list[dict[str, Any]] = []
    for raw in raw_scenes:
        if not isinstance(raw, dict):
            continue
        headline = _words(raw.get("headline"), 10)
        voice = _words(raw.get("voice"), 35)
        subtext = _words(raw.get("subtext"), 16)
        if not (voice or headline):
            continue
        voice = voice or headline
        headline = headline or _words(voice, 8)
        items_raw = raw.get("items")
        items = [_words(x, 12) for x in items_raw] if isinstance(items_raw, list) else []
        items = [x for x in items if x][:3]
        for filler in (subtext, headline):
            if len(items) < 2 and filler and filler not in items:
                items.append(filler)
        layout = str(raw.get("layout") or "")
        if layout not in allowed_layouts:
            layout = ""
        sc_outro = str(raw.get("outro_style") or "").strip().lower()
        if sc_outro not in OUTRO_STYLES:
            sc_outro = top_outro
        try:
            img_idx = int(raw.get("image_index", 0))
        except (TypeError, ValueError):
            img_idx = 0
        if valid_images:
            img_idx = max(0, min(len(valid_images) - 1, img_idx))
        else:
            img_idx = 0

        sc_obj: dict[str, Any] = {
            "layout": layout,
            "voice": voice,
            "headline": headline,
            "subtext": subtext,
            "badge": _words(raw.get("badge"), 4)[:24],
            "items": items,
            "metric_value": clean_for_display(str(raw.get("metric_value") or ""), 12),
            "metric_label": _words(raw.get("metric_label"), 7),
        }
        if layout == "product_showcase" and valid_images:
            sc_obj["image_index"] = img_idx
        if sc_outro:
            sc_obj["outro_style"] = sc_outro
        scenes.append(sc_obj)

    scenes = scenes[:max_scenes]
    if len(scenes) < min_scenes:
        raise ValueError(f"AI trả về ít hơn {min_scenes} cảnh.")

    # Khi tạo mới có ảnh sản phẩm đính kèm mà AI chưa bố trí product_showcase, tự chèn vào cảnh 2.
    if ensure_product_scene and valid_images and not any(sc["layout"] == "product_showcase" for sc in scenes):
        target_idx = 1 if len(scenes) >= 3 else 0
        scenes[target_idx]["layout"] = "product_showcase"
        scenes[target_idx]["image_index"] = 0

    title = _words(data.get("title"), 12) or scenes[0]["headline"]

    # Layout đa dạng, không lặp 2 cảnh liền nhau.
    for i, sc in enumerate(scenes):
        prev = scenes[i - 1]["layout"] if i else None
        used = {s["layout"] for s in scenes[:i]}
        if not sc["layout"] or sc["layout"] == prev:
            pool = [l for l in STANDARD_LAYOUTS if l != prev and l not in used] or [l for l in STANDARD_LAYOUTS if l != prev]
            sc["layout"] = pool[i % len(pool)]
        if sc["layout"] == "stats_counter" and not re.search(r"\d", sc["metric_value"]):
            sc["metric_value"] = "100%"
        if sc["layout"] == "before_after":
            sc["items"] = [x for x in (strip_before_after_prefix(it) for it in sc["items"]) if x]
            sc["subtext"] = strip_before_after_prefix(sc["subtext"])
        if sc["layout"] == "product_showcase" and valid_images:
            sc["image_index"] = max(0, min(len(valid_images) - 1, int(sc.get("image_index", 0))))
        if sc["layout"] == "cta_outro":
            if sc.get("outro_style") not in OUTRO_STYLES:
                seed = sum(ord(ch) for ch in (title + sc["headline"]))
                sc["outro_style"] = OUTRO_STYLES[seed % len(OUTRO_STYLES)]
        else:
            sc.pop("outro_style", None)
        sc["id"] = i + 1

    # Cảnh liền kề (sau khi sửa) vẫn phải khác nhau.
    for i in range(1, len(scenes)):
        if scenes[i]["layout"] == scenes[i - 1]["layout"]:
            nxt = scenes[i + 1]["layout"] if i + 1 < len(scenes) else None
            scenes[i]["layout"] = next(l for l in STANDARD_LAYOUTS if l != scenes[i - 1]["layout"] and l != nxt)

    ai_theme = normalize_theme(str(data.get("theme") or ""))
    if theme_override in THEMES:
        theme = theme_override
    elif ai_theme:
        theme = ai_theme
    else:
        theme = fallback_theme if fallback_theme in THEMES else DEFAULT_THEME

    show_counter = _parse_bool(data.get("show_counter"), default_show_counter)
    show_subtitle = _parse_bool(data.get("show_subtitle"), default_show_subtitle)
    if "custom_colors" in data:
        custom_colors = sanitize_custom_colors(data.get("custom_colors"))
    else:
        custom_colors = sanitize_custom_colors(default_custom_colors)

    result: dict[str, Any] = {
        "title": title,
        "theme": theme,
        "show_counter": show_counter,
        "show_subtitle": show_subtitle,
        "scenes": scenes,
    }
    if custom_colors:
        result["custom_colors"] = custom_colors
    if valid_images:
        result["product_images"] = valid_images
    rev_note = _clean_revision_note(data.get("revision_note"))
    if rev_note:
        result["_revision_note"] = rev_note
    return result


def fallback_storyboard(
    text: str,
    theme: str | None,
    product_images: list[str] | None = None,
) -> dict[str, Any]:
    """Kịch bản dựng cục bộ (không AI): chia văn bản thành 4 cảnh theo layout xoay vòng."""
    clean = clean_for_display(text, MAX_INPUT_CHARS)
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()] or [clean or "Video giới thiệu"]
    while len(sents) < 4:
        sents.append(sents[-1])
    valid_images = sanitize_product_images(product_images)
    n = 4
    step = len(sents) / n
    picks = [sents[int(i * step)] for i in range(n)]
    order = (
        ["hero_hook", "product_showcase", "phone_mockup", "cta_outro"]
        if valid_images
        else ["hero_hook", "social_cards", "phone_mockup", "cta_outro"]
    )
    scenes = []
    for i, p in enumerate(picks):
        sc: dict[str, Any] = {
            "layout": order[i],
            "voice": _words(p, 28),
            "headline": _words(p, 8),
            "subtext": "",
            "badge": ["Mới", "Sản phẩm" if valid_images else "Nổi bật", "Tiện lợi", "Thử ngay"][i],
            "items": [_words(p, 8), _words(sents[(i + 1) % len(sents)], 8)],
            "metric_value": "",
            "metric_label": "",
        }
        if order[i] == "product_showcase":
            sc["image_index"] = 0
        scenes.append(sc)
    return normalize_storyboard(
        {"title": scenes[0]["headline"], "scenes": scenes},
        theme,
        product_images=valid_images,
        reject_cjk=False,
    )


# ---------------------------------------------------------------- AI Đạo diễn (Gemini -> Groq -> OpenRouter)
_SCHEMA_HELP = f"""Trả về DUY NHẤT một JSON thuần (không markdown, không giải thích), toàn bộ tiếng Việt có dấu, tuyệt đối không dùng tiếng Trung/emoji; chỉ dùng dấu gạch ngang ngắn "-" và ngoặc kép "...", KHÔNG dùng dấu gạch dài "—":
{{
  "title": "tiêu đề video ngắn",
  "theme": "một trong: {', '.join(THEMES)}",
  "show_counter": true,
  "show_subtitle": true,
  "custom_colors": null,
  "scenes": [
    {{
      "id": 1,
      "layout": "một trong: {', '.join(LAYOUTS)}",
      "voice": "lời thoại 15-20 từ tiếng Việt tự nhiên (~4-5 giây), không hashtag, không link",
      "headline": "tối đa 10 từ",
      "subtext": "tối đa 16 từ",
      "badge": "nhãn ngắn 1-3 từ",
      "items": ["2-3 ý ngắn dưới 10 từ"],
      "metric_value": "con số nổi bật vd 85% hoặc 3x hoặc 10K",
      "metric_label": "mô tả con số, dưới 6 từ",
      "outro_style": "chỉ dùng cho layout cta_outro: pulse_ring | minimal_card | kinetic_banner",
      "image_index": 0
    }}
  ]
}}
Quy tắc trường bổ sung & Hệ thống Đạo diễn Thị giác:
- "show_counter": true (mặc định hiển thị số thứ tự cảnh 01 / 05 góc trên phải; đặt false nếu người dùng yêu cầu bỏ/ẩn số trang).
- "show_subtitle": true (mặc định hiển thị hộp phụ đề đáy; đặt false nếu người dùng yêu cầu tắt/bỏ phụ đề).
- "custom_colors": null nếu giữ nguyên preset theme chuẩn; ngược lại điền object gồm tối đa 5 nhóm tham số thị giác sau:
  1. "mode": một trong {', '.join(MODES)} ("light" tự đổi toàn bộ chữ sang đen sắc nét trên nền sáng, thẻ sáng, phụ đề tương phản cao).
  2. "bg", "accent1", "accent2" (và tùy chọn "card_bg"): mã màu Hex hợp lệ (vd "#FFFBF5"). Lưu ý khi mode là "light", chọn accent1/accent2 đủ đậm rõ để chữ và nút không bị chìm.
  3. "glow": một trong {', '.join(GLOW_MODES)} ("none" tắt sạch mọi quầng sáng nền, "subtle" giảm quầng cực nhẹ cho nền sáng/pastel, "normal" quầng mặc định).
  4. "backdrop": một trong {', '.join(BACKDROPS)} ("flat" nền phẳng sạch, "grid" kẻ ô vuông sổ tay Muji, "lined" giấy kẻ dòng ngang ghi chú, "watercolor" loang màu nước ấm áp, "starlight" nền tối bụi sao ánh kim lấp lánh, "tech_grid" lưới tọa độ công nghệ).
  5. "card_style": một trong {', '.join(CARD_STYLES)} ("clean" thẻ Bento phẳng hiện đại, "glass" thẻ kính mờ, "doodle" viền nét vẽ tay + băng dính washi tape + họa tiết SVG góc, "pop" viền đen đậm + bóng cứng kiểu Pop Art/Neo-Brutalism, "dashed" viền nét đứt kiểu ghi chú).
- Hướng dẫn ánh xạ ngôn ngữ tự nhiên sang custom_colors (ƯU TIÊN SỐ 1 cho mô tả phong cách/màu sắc của người dùng, tự động ghi đè preset dropdown):
  + F&B / trà sữa / cafe / mỹ phẩm sáng sạch -> mode "light", backdrop "flat" hoặc "watercolor", card_style "clean", glow "none" hoặc "subtle", màu kem/pastel/trắng sáng hài hòa.
  + Học tập / mẹo vặt / sổ tay / ghi chú -> mode "light", backdrop "grid" hoặc "lined", card_style "doodle" hoặc "dashed", glow "none".
  + Tarot / nước hoa / sang trọng / huyền bí -> mode "dark", backdrop "starlight", card_style "glass", glow "subtle" hoặc "normal".
  + Săn sale / deal sốc / khuyến mãi nổi bật -> card_style "pop", backdrop "flat" hoặc "grid", glow "none".
  + Công nghệ / AI / lập trình -> mode "dark", backdrop "tech_grid", card_style "glass", glow "normal" hoặc "subtle".
  + Thương hiệu có màu đặc trưng (vd Monster -> bg "#050505", accent1 "#95D600", accent2 "#22C55E"; matcha -> mode "light", bg "#F4F8F2", accent1 "#2F6B3C", accent2 "#65A30D", glow "none").
- "outro_style" (cho cảnh cta_outro): linh hoạt luân phiên 3 kiểu: "pulse_ring" (vòng tròn năng lượng), "minimal_card" (thẻ kính tối giản sang trọng), "kinetic_banner" (biểu ngữ chữ động nổi bật).
Ý nghĩa layout: hero_hook (mở đầu gây chú ý), search_typing (headline là câu tìm kiếm tự gõ), social_cards (items là 2-3 bài đăng/bình luận), stats_counter (số chạy đếm + biểu đồ), before_after (items[0]=trước/vấn đề, items[1]=sau/giải pháp), phone_mockup (items là thông báo điện thoại), terminal_code (items là dòng log thành công), product_showcase (trình diễn ảnh sản phẩm thật kèm image_index 0..2 - CHỈ dùng khi có ảnh sản phẩm đính kèm), cta_outro (kêu gọi hành động, đặt cuối)."""

_CREATE_PROMPT = """Bạn là đạo diễn video hoạt họa UI ngắn (TikTok/Reels) tiếng Việt.
Hãy dựng storyboard từ {lo} đến {hi} cảnh (mặc định 4-5 cảnh ~20 giây nếu người dùng không nêu thời lượng). Nếu người dùng yêu cầu độ dài cụ thể (vd "làm dài 45 giây", "ngắn 15 giây", "1 phút"...), tự quy đổi số cảnh (~4-5 giây/cảnh, 15-20 từ thoại/cảnh) sao cho tổng thời lượng khớp sát yêu cầu.
Mỗi cảnh dùng một layout KHÁC với cảnh liền trước; cảnh đầu nên là hero_hook và cảnh cuối là cta_outro (chọn outro_style đa dạng phù hợp sắc thái nội dung).
ƯU TIÊN SỐ 1 cho mọi yêu cầu về màu sắc, ánh sáng, nền, khung thẻ, phong cách mà người dùng viết trong nội dung gốc (tự động ghi đè preset của dropdown bằng "theme" và "custom_colors" phù hợp).
{theme_hint}
{product_hint}
Nội dung gốc:
\"\"\"{content}\"\"\"
{url_block}
{schema}"""

_REVISE_PROMPT = """Bạn là đạo diễn video hoạt họa UI. Dưới đây là storyboard hiện tại (JSON) và góp ý của người dùng. Chỉ sửa những phần người dùng yêu cầu (đổi layout, đổi màu/phong cách theme, đổi custom_colors gồm mode/bg/accent1/accent2/card_bg/glow/backdrop/card_style, bật/tắt show_counter hoặc show_subtitle, đổi outro_style, sửa câu thoại, thay đổi thời lượng/thêm hoặc bớt cảnh); giữ nguyên các cảnh và thiết lập còn lại.
Kết quả có từ {lo} đến {hi} cảnh, không có 2 cảnh liền nhau cùng layout. Nếu người dùng yêu cầu đổi thời lượng cụ thể (vd "kéo dài thành 45 giây", "rút gọn 15 giây"), quy đổi ~4-5 giây/cảnh (15-20 từ thoại/cảnh).
BẮT BUỘC trả thêm trường "revision_note" ở cấp ngoài cùng JSON: 1 câu tóm tắt ngắn gọn bằng tiếng Việt những gì bạn vừa thay đổi (tối đa 160 ký tự, chỉ dùng "-" và "...", vd "Đã ẩn số trang góc trên phải và đổi nền giấy kẻ ô màu kem kèm viền doodle, tắt glow").
Cờ điều khiển quan trọng:
- ƯU TIÊN SỐ 1 cho góp ý của người dùng (tự động ghi đè preset dropdown nếu góp ý mô tả phong cách/màu sắc/chất liệu nền/khung thẻ cụ thể).
- Nếu góp ý bảo "bỏ số trang", "ẩn số cảnh", "tắt 01/05" -> đặt "show_counter": false (ngược lại "hiện số trang" -> true).
- Nếu góp ý bảo "tắt phụ đề", "bỏ phụ đề", "ẩn chữ dưới đáy" -> đặt "show_subtitle": false (ngược lại "bật phụ đề" -> true).
- Nếu góp ý đổi kiểu màn kết -> đổi "outro_style" của cảnh cta_outro sang một trong: "pulse_ring", "minimal_card", "kinetic_banner".
- Nếu góp ý chỉnh một phần thị giác (vd chỉ bảo "tắt glow", "đổi nền kẻ ô", "thêm viền doodle") -> giữ nguyên các khóa còn lại trong custom_colors cũ và chỉ cập nhật phần người dùng yêu cầu. Nếu góp ý đổi hẳn sang 1 trong 4 theme chuẩn mà không cần tùy biến riêng -> đặt "custom_colors": null. Nếu góp ý không nhắc tới màu sắc/phong cách -> giữ nguyên theme và custom_colors cũ.
4 mã theme hợp lệ (chỉ dùng chính xác 1 trong 4 mã này cho trường "theme"):
- "linear-dark": nền đen tối giản ánh sáng xanh/tím (Linear Dark)
- "cyber-neon": nền tối tím/cyan neon nổi bật (Cyber Neon)
- "apple-light": nền sáng trắng tối giản kiểu Apple (Apple Light)
- "sunset-glow": nền tối ánh cam/hồng hoàng hôn điện ảnh (Sunset Glow)
{theme_hint}
{product_hint}
Storyboard hiện tại:
{storyboard}

Góp ý của người dùng:
\"\"\"{instruction}\"\"\"

{schema}"""


def _loads_tolerant_json(raw_text: str) -> Any:
    try:
        return json.loads(raw_text, strict=False)
    except json.JSONDecodeError:
        no_trailing = _TRAILING_COMMA_RE.sub(r"\1", raw_text)
        return json.loads(no_trailing, strict=False)


def _parse_json_obj(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.IGNORECASE)
    try:
        data = _loads_tolerant_json(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if not m:
            raise ValueError("Phản hồi AI không có JSON.")
        data = _loads_tolerant_json(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("JSON không hợp lệ.")
    return data


def _post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: tuple[float, float] = (5, 30),
) -> dict[str, Any]:
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _is_model_on_cooldown(model_key: str) -> bool:
    now = time.monotonic()
    with _AI_COOLDOWN_LOCK:
        until = _AI_MODEL_COOLDOWNS.get(model_key, 0.0)
        if until <= now:
            _AI_MODEL_COOLDOWNS.pop(model_key, None)
            return False
        return True


def _record_model_429(model_key: str, exc: Exception) -> None:
    if not isinstance(exc, requests.HTTPError) or exc.response is None:
        return
    if exc.response.status_code != 429:
        return
    body = str(getattr(exc.response, "text", "") or "")
    low = body.lower()
    is_day = "PerDay" in body or "limit: 0" in body or "per day" in low or "per_day" in low
    cooldown = _AI_429_DAY_COOLDOWN_SEC if is_day else _AI_429_MINUTE_COOLDOWN_SEC
    with _AI_COOLDOWN_LOCK:
        _AI_MODEL_COOLDOWNS[model_key] = time.monotonic() + cooldown


def _call_ai_chain(
    prompt: str,
    theme_override: str | None,
    max_scenes: int,
    min_scenes: int,
    fallback_theme: str = DEFAULT_THEME,
    product_images: list[str] | None = None,
    default_show_counter: bool = True,
    default_show_subtitle: bool = True,
    default_custom_colors: dict[str, str] | None = None,
    ensure_product_scene: bool = False,
    reject_cjk: bool = False,
) -> tuple[dict[str, Any], str]:
    """Gemini Flash hiện hành (theo document_ai/web_auditor) -> Groq llama-3.3-70b-versatile -> openrouter/free."""
    load_dotenv(override=True)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    errors: list[str] = []
    deadline = time.monotonic() + _AI_CHAIN_BUDGET_SEC

    def bad(key: str) -> bool:
        return not key or "your_" in key.lower()

    def budget_timeout() -> tuple[float, float] | None:
        rem = deadline - time.monotonic()
        if rem <= 1.0:
            return None
        return (min(5.0, rem), min(30.0, rem))

    def finish(text: str, model: str) -> tuple[dict[str, Any], str]:
        return (
            normalize_storyboard(
                _parse_json_obj(text),
                theme_override=theme_override,
                max_scenes=max_scenes,
                min_scenes=min_scenes,
                fallback_theme=fallback_theme,
                product_images=product_images,
                default_show_counter=default_show_counter,
                default_show_subtitle=default_show_subtitle,
                default_custom_colors=default_custom_colors,
                ensure_product_scene=ensure_product_scene,
                reject_cjk=reject_cjk,
            ),
            model,
        )

    if not bad(gemini_key):
        for model in ("gemini-4-hydrogen", "gemini-3.6-flash"):
            to = budget_timeout()
            if to is None:
                errors.append("hết ngân sách 60s")
                break
            if _is_model_on_cooldown(model):
                errors.append(f"{model}: cooldown 429")
                continue
            try:
                body = _post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    {"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                    {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"}},
                    timeout=to,
                )
                parts = (body["candidates"][0].get("content") or {}).get("parts") or []
                return finish("".join(p.get("text", "") for p in parts if isinstance(p, dict)), model)
            except Exception as exc:  # noqa: BLE001
                _record_model_429(model, exc)
                errors.append(f"{model}: {type(exc).__name__}")
    else:
        errors.append("thiếu GEMINI_API_KEY")

    if not bad(groq_key):
        to = budget_timeout()
        if to is None:
            errors.append("hết ngân sách 60s")
        elif _is_model_on_cooldown("groq:llama-3.3-70b-versatile"):
            errors.append("groq: cooldown 429")
        else:
            try:
                body = _post_json(
                    "https://api.groq.com/openai/v1/chat/completions",
                    {"Content-Type": "application/json", "Authorization": f"Bearer {groq_key}"},
                    {"model": "llama-3.3-70b-versatile", "temperature": 0.7, "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": prompt}]},
                    timeout=to,
                )
                return finish(str(body["choices"][0]["message"]["content"] or ""), "llama-3.3-70b-versatile")
            except Exception as exc:  # noqa: BLE001
                _record_model_429("groq:llama-3.3-70b-versatile", exc)
                errors.append(f"groq: {type(exc).__name__}")

    if not bad(or_key):
        to = budget_timeout()
        if to is None:
            errors.append("hết ngân sách 60s")
        elif _is_model_on_cooldown("openrouter:free"):
            errors.append("openrouter: cooldown 429")
        else:
            try:
                body = _post_json(
                    "https://openrouter.ai/api/v1/chat/completions",
                    {"Content-Type": "application/json", "Authorization": f"Bearer {or_key}"},
                    {"model": "openrouter/free", "temperature": 0.7, "messages": [{"role": "user", "content": prompt}]},
                    timeout=to,
                )
                return finish(str(body["choices"][0]["message"]["content"] or ""), "openrouter/free")
            except Exception as exc:  # noqa: BLE001
                _record_model_429("openrouter:free", exc)
                errors.append(f"openrouter: {type(exc).__name__}")

    raise RuntimeError("AI đạo diễn thất bại (" + "; ".join(errors) + ").")


def _theme_hint(theme: str | None) -> str:
    if theme:
        return (
            f'Preset dropdown mặc định là "{theme}". '
            'Tuy nhiên ƯU TIÊN SỐ 1 là yêu cầu màu sắc/phong cách trong nội dung của người dùng: '
            'nếu người dùng mô tả phong cách riêng (nền sáng, màu kem/pastel, sổ tay kẻ ô, màu nước, tarot sao lấp lánh, pop art, tắt glow, màu thương hiệu...), '
            'hãy tự động ghi đè preset dropdown bằng "theme" và "custom_colors" (mode, bg, accent1, accent2, card_bg, glow, backdrop, card_style) khớp sát mô tả. '
            'Chỉ giữ nguyên preset dropdown với "custom_colors": null khi nội dung không đề cập phong cách/màu sắc cụ thể.'
        )
    return "Chọn theme và custom_colors (nếu cần) phù hợp nhất với sắc thái và mô tả của nội dung."


def _product_hint(count: int) -> str:
    if count == 1:
        return (
            "Người dùng đã đính kèm 1 ảnh sản phẩm thật (image_index: 0). "
            'Hãy bố trí 1-2 cảnh dùng layout "product_showcase" kèm "image_index": 0 để trình diễn ảnh sản phẩm thật.'
        )
    if count >= 2:
        max_idx = count - 1
        idx_list = ", ".join(str(i) for i in range(count))
        return (
            f"Người dùng đã đính kèm {count} ảnh thật (chỉ số image_index hợp lệ: {idx_list}). "
            f'Hãy phân bổ hợp lý TẤT CẢ {count} ảnh ({idx_list}) vào các cảnh dùng layout "product_showcase" (không bỏ sót ảnh nào, lưu ý không đặt 2 cảnh product_showcase liền kề nhau): '
            "ví dụ đặt ảnh sản phẩm chính ở các cảnh nổi bật giữa video, và đặt ảnh logo/thương hiệu ở cảnh giới thiệu thương hiệu hoặc cảnh gần CTA nếu hợp lý."
        )
    return 'Không có ảnh sản phẩm đính kèm: tuyệt đối KHÔNG dùng layout "product_showcase".'


def generate_storyboard_with_ai(
    content: str,
    theme: str | None,
    product_images: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Đọc URL (nếu có) rồi nhờ AI viết storyboard. Không bao giờ gửi Base64 ảnh vào LLM."""
    content = (content or "")[:MAX_INPUT_CHARS]
    valid_images = sanitize_product_images(product_images)
    url = extract_url(content)
    url_block = ""
    if url:
        try:
            ctx = fetch_url_context(url)
            if ctx:
                url_block = "Thông tin trích từ trang web (dựng video giới thiệu sản phẩm/tính năng):\n" + ctx
        except Exception:  # noqa: BLE001
            url_block = ""
    prompt = _CREATE_PROMPT.format(
        lo=MIN_SCENES,
        hi=MAX_SCENES,
        theme_hint=_theme_hint(theme),
        product_hint=_product_hint(len(valid_images)),
        content=_URL_RE.sub(" ", content).strip() or (url or ""),
        url_block=url_block,
        schema=_SCHEMA_HELP,
    )
    # Không khóa theme_override để AI có thể ghi đè preset dropdown khi người dùng mô tả phong cách riêng.
    reject_cjk = not bool(_CJK_RE.search(content or ""))
    board, model = _call_ai_chain(
        prompt,
        theme_override=None,
        max_scenes=MAX_SCENES,
        min_scenes=MIN_SCENES,
        fallback_theme=theme or DEFAULT_THEME,
        product_images=valid_images,
        ensure_product_scene=True,
        reject_cjk=reject_cjk,
    )
    board.pop("_revision_note", None)
    return board, model


def _serialize_revise_board(board_for_llm: dict[str, Any], limit: int = _MAX_REVISE_BOARD_JSON_CHARS) -> str:
    raw = json.dumps(board_for_llm, ensure_ascii=False)
    if len(raw) <= limit:
        return raw

    raw_scenes = [sc for sc in (board_for_llm.get("scenes") or []) if isinstance(sc, dict)][:REVISE_MAX_SCENES]

    def build_compact(voice_lim: int, head_lim: int, sub_lim: int, item_lim: int) -> str:
        compact: dict[str, Any] = {}
        for k in ("title", "theme", "show_counter", "show_subtitle", "custom_colors", "outro_style"):
            if k in board_for_llm:
                val = board_for_llm[k]
                if k == "title" and isinstance(val, str):
                    val = val[:head_lim]
                compact[k] = val
        c_scenes: list[dict[str, Any]] = []
        for idx, sc in enumerate(raw_scenes):
            c_sc: dict[str, Any] = {
                "id": sc.get("id", idx + 1),
                "layout": sc.get("layout", ""),
                "voice": str(sc.get("voice") or "")[:voice_lim],
                "headline": str(sc.get("headline") or "")[:head_lim],
                "subtext": str(sc.get("subtext") or "")[:sub_lim],
                "badge": str(sc.get("badge") or "")[:24],
                "items": [str(it or "")[:item_lim] for it in (sc.get("items") or [])[:3]],
                "metric_value": str(sc.get("metric_value") or "")[:16],
                "metric_label": str(sc.get("metric_label") or "")[:40],
            }
            if "image_index" in sc:
                c_sc["image_index"] = sc["image_index"]
            if "outro_style" in sc:
                c_sc["outro_style"] = sc["outro_style"]
            c_scenes.append(c_sc)
        compact["scenes"] = c_scenes
        return json.dumps(compact, ensure_ascii=False)

    for v_lim, h_lim, s_lim, i_lim in ((280, 90, 120, 80), (160, 60, 70, 50), (80, 40, 40, 30), (40, 24, 0, 20)):
        candidate = build_compact(v_lim, h_lim, s_lim, i_lim)
        if len(candidate) <= limit:
            return candidate
    return build_compact(24, 16, 0, 12)


def revise_storyboard_with_ai(
    old: dict[str, Any],
    instruction: str,
    theme: str | None = None,
) -> tuple[dict[str, Any], str]:
    old_theme = normalize_theme(str(old.get("theme") or "")) or DEFAULT_THEME
    req_theme = normalize_theme(theme)
    old_images = sanitize_product_images(old.get("product_images"))
    old_show_counter = _parse_bool(old.get("show_counter"), True)
    old_show_subtitle = _parse_bool(old.get("show_subtitle"), True)
    old_custom_colors = sanitize_custom_colors(old.get("custom_colors"))
    old_history = sanitize_revision_history(old.get("revision_history"))

    if req_theme and req_theme != old_theme:
        theme_hint = (
            f'Người dùng đang chọn phong cách "{req_theme}" trên giao diện; '
            'tuy nhiên nếu góp ý bên dưới yêu cầu một phong cách/màu/chất liệu nền/khung thẻ khác thì BẮT BUỘC ưu tiên đổi "theme" và "custom_colors" theo góp ý.'
        )
        fallback = req_theme
    else:
        theme_hint = (
            "Nếu góp ý yêu cầu đổi màu sắc, nền, ánh sáng glow, khung thẻ hoặc phong cách "
            '(vd nền sáng sạch, giấy kẻ ô, màu nước, sao lấp lánh, viền doodle, pop art, tắt glow, màu thương hiệu...), '
            f'BẮT BUỘC cập nhật "theme" và "custom_colors" tương ứng. Nếu góp ý không nhắc tới phong cách/màu sắc, giữ nguyên theme "{old_theme}" và custom_colors cũ.'
        )
        fallback = old_theme

    # Không đưa đường dẫn/dữ liệu ảnh hoặc lịch sử sửa vào JSON prompt LLM.
    board_for_llm = {k: v for k, v in old.items() if k not in ("product_images", "revision_history")}
    board_json = _serialize_revise_board(board_for_llm)
    reject_cjk = not bool(_CJK_RE.search(instruction or "")) and not bool(_CJK_RE.search(board_json))
    prompt = _REVISE_PROMPT.format(
        lo=REVISE_MIN_SCENES,
        hi=REVISE_MAX_SCENES,
        theme_hint=theme_hint,
        product_hint=_product_hint(len(old_images)),
        storyboard=board_json,
        instruction=instruction[:1200],
        schema=_SCHEMA_HELP,
    )
    # Không truyền theme_override để ưu tiên tuyệt đối theme mới AI trả về từ góp ý.
    board, model = _call_ai_chain(
        prompt,
        theme_override=None,
        max_scenes=REVISE_MAX_SCENES,
        min_scenes=REVISE_MIN_SCENES,
        fallback_theme=fallback,
        product_images=old_images,
        default_show_counter=old_show_counter,
        default_show_subtitle=old_show_subtitle,
        default_custom_colors=old_custom_colors,
        reject_cjk=reject_cjk,
    )
    rev_note = board.pop("_revision_note", "") or "Đã cập nhật kịch bản theo góp ý."
    entry = {
        "request": " ".join((instruction or "").split())[:300],
        "note": rev_note,
        "timestamp": datetime.now().strftime("%H:%M %d/%m"),
    }
    board["revision_history"] = (old_history + [entry])[-30:]
    return board, model


def scene_summary(storyboard: dict[str, Any]) -> str:
    return " • ".join(f"Cảnh {i + 1}: {LAYOUT_LABELS.get(s.get('layout'), s.get('layout', ''))}" for i, s in enumerate(storyboard.get("scenes") or []))


# ---------------------------------------------------------------- Dọn dẹp / an toàn đường dẫn
def _clear_dir_contents(
    directory: Path,
    skip_dirs: set[Path] | None = None,
    skip_files: set[str] | None = None,
) -> int:
    removed = 0
    if not directory.exists():
        return 0
    resolved_skip_dirs = {Path(p).resolve() for p in (skip_dirs or set())}
    skip_file_names = set(skip_files or set())
    for item in list(directory.iterdir()):
        if item.name == ".gitkeep":
            continue
        try:
            if item.is_dir():
                if item.resolve() in resolved_skip_dirs:
                    continue
                shutil.rmtree(item)
            else:
                if item.name in skip_file_names:
                    continue
                item.unlink()
                removed += 1
        except (PermissionError, OSError) as exc:
            print(f"[Video Studio] Cảnh báo: bỏ qua '{item}' khi dọn dẹp: {exc}", flush=True)
    return removed


def clear_video_files() -> int:
    """Xóa mọi file trong static/videos/ và static/uploads/ (giữ file/thư mục đang render, thư mục gốc và .gitkeep)."""
    with _ACTIVE_LOCK:
        active_dirs = {Path(p).resolve() for p in _ACTIVE_WORK_DIRS}
        active_uploads = set(_ACTIVE_UPLOADS)
    removed = _clear_dir_contents(VIDEOS_DIR, skip_dirs=active_dirs)
    _clear_dir_contents(UPLOADS_DIR, skip_files=active_uploads)
    return removed


def safe_video_path(filename: str) -> Path | None:
    name = os.path.basename(filename or "")
    if not name or name != filename or not name.lower().endswith(".mp4"):
        return None
    path = VIDEOS_DIR / name
    return path if path.is_file() else None


# ---------------------------------------------------------------- Auto-Edit Clip (Recap / Montage nhiều clip)
MIN_MONTAGE_CLIPS = 2
MAX_MONTAGE_CLIPS = 15
MAX_CLIP_FILE_BYTES = 150 * 1024 * 1024  # 150 MB / clip
MAX_TOTAL_CLIPS_BYTES = 900 * 1024 * 1024  # 900 MB tổng mỗi lượt ghép
MAX_BGM_FILE_BYTES = 50 * 1024 * 1024  # 50 MB nhạc nền
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".webm"}
ALLOWED_BGM_EXTS = {".mp3", ".wav", ".m4a"}

ASPECT_PRESETS: dict[str, tuple[int, int]] = {
    "16:9": (1280, 720),
    "9:16": (1080, 1920),
}
VALID_TRANSITIONS = ("fade", "dissolve", "slideleft", "wipeleft", "random")
TRANSITION_CYCLE = ("fade", "slideleft", "dissolve", "wipeleft")
TRANSITION_LABELS: dict[str, str] = {
    "fade": "Mờ dần",
    "dissolve": "Hòa tan",
    "slideleft": "Trượt ngang",
    "wipeleft": "Quét màn",
    "random": "Chuyển cảnh ngẫu nhiên",
}
ORIGINAL_AUDIO_MODES = ("mute", "keep_first", "soft_all")


def _run_with_filter_script(
    base_before_filter: list[str],
    script_path: Path,
    base_after_filter: list[str],
    timeout: int = 900,
    cwd: Path | str | None = None,
) -> subprocess.CompletedProcess:
    """Chạy FFmpeg đọc filter_complex từ file (`-/filter_complex` trên FFmpeg 7+/8+/9+, fallback `-filter_complex_script` cho bản cũ)."""
    cmd_modern = [*base_before_filter, "-/filter_complex", str(script_path), *base_after_filter]
    proc = _run(cmd_modern, timeout=timeout, cwd=cwd)
    if proc.returncode != 0 and "Unrecognized option" in (proc.stderr or ""):
        cmd_legacy = [*base_before_filter, "-filter_complex_script", str(script_path), *base_after_filter]
        proc = _run(cmd_legacy, timeout=timeout, cwd=cwd)
    return proc


def probe_video_info(video_path: Path) -> dict[str, Any]:
    """Đọc thời lượng, độ phân giải hiển thị và kênh âm thanh trực tiếp từ stderr `ffmpeg -i` (không gọi ffprobe)."""
    ffmpeg = get_ffmpeg_exe()
    proc = _run([ffmpeg, "-hide_banner", "-i", str(video_path)], timeout=60)
    info = (proc.stderr or "") + "\n" + (proc.stdout or "")

    v_match = re.search(r"Stream\s+#\d+:\d+[^\r\n]*?:\s*Video:\s*([^\r\n]+)", info)
    if not v_match:
        raise ValueError(f"Tệp '{video_path.name}' không có luồng hình ảnh video hợp lệ.")
    v_line = v_match.group(1)
    dim_match = re.search(r"\b([1-9]\d{1,4})x([1-9]\d{1,4})\b", v_line)
    raw_w = int(dim_match.group(1)) if dim_match else 1280
    raw_h = int(dim_match.group(2)) if dim_match else 720

    rotation = 0
    rot_dm = re.search(
        r"display\s*matrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees",
        info,
        re.IGNORECASE,
    )
    rot_tag = re.search(r"^\s*rotate\s*:\s*(-?\d+(?:\.\d+)?)", info, re.IGNORECASE | re.MULTILINE)
    if rot_dm:
        rotation = int(round(float(rot_dm.group(1)))) % 360
    elif rot_tag:
        rotation = int(round(float(rot_tag.group(1)))) % 360

    disp_w, disp_h = (raw_h, raw_w) if rotation in (90, 270) else (raw_w, raw_h)
    even_w = max(2, disp_w - (disp_w % 2))
    even_h = max(2, disp_h - (disp_h % 2))

    has_audio = bool(re.search(r"Stream\s+#\d+:\d+[^\r\n]*?:\s*Audio:", info))

    duration = 0.0
    dur_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
    if dur_match:
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        duration = h * 3600 + m * 60 + s
    else:
        probe_null = _run([ffmpeg, "-hide_banner", "-vn", "-i", str(video_path), "-f", "null", "-"], timeout=120)
        t_matches = re.findall(
            r"time=(\d+):(\d+):(\d+(?:\.\d+)?)",
            (probe_null.stderr or "") + "\n" + (probe_null.stdout or ""),
        )
        if t_matches:
            lh, lm, ls = t_matches[-1]
            duration = int(lh) * 3600 + int(lm) * 60 + float(ls)

    if duration <= 0:
        raise ValueError(f"Không đọc được thời lượng video '{video_path.name}'.")

    return {
        "raw_width": raw_w,
        "raw_height": raw_h,
        "rotation": rotation,
        "width": even_w,
        "height": even_h,
        "duration": duration,
        "has_audio": has_audio,
    }


def _normalize_single_clip(
    src_path: Path,
    orig_label: str,
    clip_idx: int,
    total_clips: int,
    target_w: int,
    target_h: int,
    target_clip_dur: float,
    original_audio_mode: str,
    out_norm_path: Path,
) -> tuple[float, bool]:
    """Chuẩn hóa 1 clip về đúng target_w x target_h (scale phủ kín + crop giữa), 30fps, yuv420p, setsar=1, kèm audio stereo 44.1kHz."""
    info = probe_video_info(src_path)
    src_dur = float(info["duration"])
    if src_dur < 0.45:
        raise ValueError(f"Clip '{orig_label}' quá ngắn ({src_dur:.2f}s), cần tối thiểu 0.5 giây mỗi clip.")

    # Cắt thời lượng thông minh: giữ nguyên nếu ngắn (trừ biên an toàn 0.04s); nếu dài hơn thì lấy đoạn đầu cho clip đầu/cuối, đoạn giữa cho các clip giữa.
    if src_dur <= target_clip_dur + 0.06:
        ss = 0.0
        cut_dur = max(0.40, round(src_dur - 0.04, 3))
    else:
        cut_dur = round(target_clip_dur, 3)
        if clip_idx == 0 or clip_idx == total_clips - 1:
            ss = 0.0
        else:
            ss = round(max(0.0, (src_dur - cut_dur) / 2.0), 3)

    vf = (
        f"scale=iw*sar:ih,"
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
        f"crop={target_w}:{target_h},"
        f"fps=30,format=yuv420p,setsar=1"
    )

    use_real_audio = False
    audio_vol_filter = ""
    if info["has_audio"]:
        if original_audio_mode == "keep_first" and clip_idx == 0:
            use_real_audio = True
            fade_d = min(1.2, max(0.35, round(cut_dur * 0.35, 3)))
            fade_st = max(0.0, round(cut_dur - fade_d, 3))
            audio_vol_filter = f"volume=1.0,afade=t=out:st={fade_st:.3f}:d={fade_d:.3f},"
        elif original_audio_mode == "soft_all":
            use_real_audio = True
            audio_vol_filter = "volume=0.25,"

    ffmpeg = get_ffmpeg_exe()
    if use_real_audio:
        af = (
            f"{audio_vol_filter}"
            f"aresample=44100,"
            f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"apad,atrim=0:{cut_dur:.3f},asetpts=PTS-STARTPTS"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ss:.3f}",
            "-t",
            f"{cut_dur:.3f}",
            "-i",
            str(src_path),
            "-vf",
            vf,
            "-af",
            af,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-t",
            f"{cut_dur:.3f}",
            str(out_norm_path),
        ]
    else:
        # Tạo kênh âm thanh im lặng chuẩn 44.1kHz stereo bằng anullsrc để không bao giờ gãy chuỗi acrossfade/amix.
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{ss:.3f}",
            "-t",
            f"{cut_dur:.3f}",
            "-i",
            str(src_path),
            "-f",
            "lavfi",
            "-t",
            f"{cut_dur:.3f}",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf",
            vf,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-shortest",
            "-t",
            f"{cut_dur:.3f}",
            str(out_norm_path),
        ]

    proc = _run(cmd, timeout=300)
    if proc.returncode != 0 or not out_norm_path.exists() or out_norm_path.stat().st_size == 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError(f"Chuẩn hóa clip '{orig_label}' thất bại: " + " | ".join(tail)[:260])

    norm_info = probe_video_info(out_norm_path)
    return float(norm_info["duration"]), use_real_audio


def _merge_clips_with_xfade(
    norm_paths: list[Path],
    clip_durs: list[float],
    transition: str,
    work_dir: Path,
    out_merged_path: Path,
) -> tuple[float, float, list[tuple[float, float]]]:
    """Ghép nối N clip bằng `xfade` + `acrossfade` qua file filter script (tránh tràn giới hạn 32.767 ký tự CLI Windows)."""
    n = len(norm_paths)
    if n < 2:
        raise ValueError("Cần tối thiểu 2 clip để ghép chuyển cảnh.")

    min_clip_dur = min(clip_durs)
    # Giới hạn thời lượng chuyển cảnh < 1/3 độ dài clip ngắn nhất để xfade không bao giờ lỗi offset.
    trans_dur = round(min(0.5, max(0.12, min_clip_dur * 0.30)), 3)

    filter_lines: list[str] = []
    for i in range(n):
        filter_lines.append(f"[{i}:v:0]fps=30,format=yuv420p,setsar=1,settb=AVTB[vin{i}];")
        filter_lines.append(
            f"[{i}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[ain{i}];"
        )

    clip_windows: list[tuple[float, float]] = [(0.0, clip_durs[0])]
    cum_dur = clip_durs[0]
    prev_v = "vin0"
    prev_a = "ain0"

    for i in range(1, n):
        tr_name = TRANSITION_CYCLE[(i - 1) % len(TRANSITION_CYCLE)] if transition == "random" else transition
        offset = round(max(0.05, cum_dur - trans_dur), 3)
        clip_windows.append((offset, round(offset + clip_durs[i], 3)))

        next_v = "vout" if i == n - 1 else f"vx{i}"
        next_a = "aout" if i == n - 1 else f"ax{i}"
        filter_lines.append(
            f"[{prev_v}][vin{i}]xfade=transition={tr_name}:duration={trans_dur:.3f}:offset={offset:.3f}[{next_v}];"
        )
        filter_lines.append(
            f"[{prev_a}][ain{i}]acrossfade=d={trans_dur:.3f}:c1=tri:c2=tri[{next_a}]"
            + (";" if i < n - 1 else "")
        )
        cum_dur = round(offset + clip_durs[i], 3)
        prev_v = next_v
        prev_a = next_a

    script_path = work_dir / "xfade_filter.txt"
    script_path.write_text("\n".join(filter_lines), encoding="utf-8")

    before_cmd = [get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error"]
    for p in norm_paths:
        before_cmd.extend(["-i", str(p)])

    after_cmd = [
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-r",
        "30",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "2",
        str(out_merged_path),
    ]

    proc = _run_with_filter_script(before_cmd, script_path, after_cmd, timeout=900)
    if proc.returncode != 0 or not out_merged_path.exists() or out_merged_path.stat().st_size == 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("FFmpeg ghép chuyển cảnh xfade thất bại: " + " | ".join(tail)[:280])

    merged_info = probe_video_info(out_merged_path)
    return float(merged_info["duration"]), trans_dur, clip_windows


def _escape_ass_text(text: str) -> str:
    """Chuẩn hóa NFC, bỏ ký tự ngoài BMP/emoji và escape sạch `{`, `}`, `\\`, `\\n` trong lời chữ ASS."""
    normalized = unicodedata.normalize("NFC", text or "")
    normalized = _NON_BMP_RE.sub("", normalized)
    cleaned = normalized.replace("\r", " ").replace("\n", " ")
    cleaned = cleaned.replace("\\", " ")
    cleaned = cleaned.replace("{", "(").replace("}", ")")
    return " ".join(cleaned.split())


def _wrap_ass_lines(text: str, max_chars: int) -> str:
    """Tự ngắt dòng cân đối theo từ cho tiêu đề dài (dùng ký hiệu `\\N` của ASS)."""
    clean = _escape_ass_text(text)
    if not clean or len(clean) <= max_chars:
        return clean

    # Nếu tiêu đề có dấu " - " phân cách 2 vế cân đối thì ưu tiên ngắt ngay tại dấu gạch nối.
    if " - " in clean:
        parts = [p.strip() for p in clean.split(" - ", 1) if p.strip()]
        if len(parts) == 2 and max(len(parts[0]), len(parts[1])) <= max_chars + 4:
            return r"\N".join(parts)

    words = clean.split(" ")
    if len(words) <= 1:
        return clean

    # Nếu vừa trong 2 dòng, chia đôi gần tâm độ dài chuỗi để 2 dòng cân xứng đẹp mắt.
    if len(clean) <= max_chars * 2:
        half = len(clean) / 2.0
        best_idx = 1
        best_diff = 1e9
        acc = 0
        for i in range(1, len(words)):
            acc += len(words[i - 1]) + (1 if i > 1 else 0)
            diff = abs(acc - half)
            if diff < best_diff:
                best_diff = diff
                best_idx = i
        line1 = " ".join(words[:best_idx])
        line2 = " ".join(words[best_idx:])
        return f"{line1}\\N{line2}"

    lines: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for w in words:
        nxt = cur_len + (1 if cur else 0) + len(w)
        if cur and nxt > max_chars:
            lines.append(" ".join(cur))
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len = nxt
    if cur:
        lines.append(" ".join(cur))
    if len(lines) > 3:
        kept = lines[:3]
        last_line = kept[2].rstrip(" .,:;!?")
        if max_chars > 3 and len(last_line) > max_chars - 3:
            last_line = last_line[: max_chars - 3].rstrip(" .,:;!?")
        kept[2] = (last_line + "...") if last_line else "..."
        return r"\N".join(kept)
    return r"\N".join(lines[:3])


def _fmt_ass_sec(sec: float) -> str:
    cs = max(0, int(round(sec * 100)))
    total_s, rem_cs = divmod(cs, 100)
    mins, secs = divmod(total_s, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs}:{mins:02d}:{secs:02d}.{rem_cs:02d}"


def build_montage_titles_ass(
    play_res_x: int,
    play_res_y: int,
    total_dur: float,
    trans_dur: float,
    clip_windows: list[tuple[float, float]],
    opening_title: str,
    middle_caption: str,
    closing_title: str,
    out_ass_path: Path,
) -> bool:
    """Tạo file `titles.ass` khớp `PlayResX`/`PlayResY`, chữ trắng đậm viền đen dày sắc nét kèm hiệu ứng `\\fad(350,350)`."""
    open_txt = (opening_title or "").strip()[:140]
    mid_txt = (middle_caption or "").strip()[:180]
    close_txt = (closing_title or "").strip()[:140]
    if not (open_txt or mid_txt or close_txt):
        return False

    is_portrait = play_res_y > play_res_x
    if is_portrait:
        # 1080x1920 (9:16)
        top_size = 56
        top_outline = 4.4
        top_shadow = 2.0
        top_margin_v = 230
        bot_size = 44
        bot_outline = 3.8
        bot_shadow = 1.6
        bot_margin_v = 310
        margin_lr = 76
        max_top_chars = 22
        max_bot_chars = 28
    else:
        # 1280x720 (16:9)
        top_size = 44
        top_outline = 3.6
        top_shadow = 1.8
        top_margin_v = 68
        bot_size = 34
        bot_outline = 3.0
        bot_shadow = 1.5
        bot_margin_v = 64
        margin_lr = 84
        max_top_chars = 32
        max_bot_chars = 42

    header = [
        "[Script Info]",
        "Title: Auto-Edit Montage Titles",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: TitleTop,Segoe UI,{top_size},&H00FFFFFF,&H000AD6FF,&H00000000,&H78000000,"
        f"-1,0,0,0,100,100,1.2,0,1,{top_outline},{top_shadow},8,{margin_lr},{margin_lr},{top_margin_v},1",
        f"Style: CaptionBottom,Segoe UI,{bot_size},&H00FFFFFF,&H000AD6FF,&H00000000,&H78000000,"
        f"-1,0,0,0,100,100,0.6,0,1,{bot_outline},{bot_shadow},2,{margin_lr},{margin_lr},{bot_margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    events: list[str] = []
    n_clips = len(clip_windows)

    if open_txt:
        w0_st, w0_en = clip_windows[0]
        st = max(0.10, w0_st + 0.15)
        en = min(total_dur - 0.10, max(st + 1.1, w0_en - trans_dur * 0.35))
        wrapped = _wrap_ass_lines(open_txt, max_top_chars)
        if wrapped and en > st + 0.2:
            events.append(f"Dialogue: 1,{_fmt_ass_sec(st)},{_fmt_ass_sec(en)},TitleTop,,0,0,0,,{{\\fad(350,350)}}{wrapped}")

    if mid_txt:
        if n_clips >= 3:
            mid_idx = n_clips // 2
            wm_st, wm_en = clip_windows[mid_idx]
            st = max(0.20, wm_st + trans_dur * 0.35)
            en = min(total_dur - 0.15, max(st + 1.1, wm_en - trans_dur * 0.30))
        else:
            # Với 2 clip: đặt chữ dẫn ở khung dưới-giữa quanh đoạn giữa video (không đè lên tiêu đề trên).
            st = round(total_dur * 0.28, 2)
            en = round(max(st + 1.1, total_dur * 0.72), 2)
        wrapped = _wrap_ass_lines(mid_txt, max_bot_chars)
        if wrapped and en > st + 0.2:
            events.append(
                f"Dialogue: 1,{_fmt_ass_sec(st)},{_fmt_ass_sec(en)},CaptionBottom,,0,0,0,,{{\\fad(350,350)}}{wrapped}"
            )

    if close_txt:
        wl_st, wl_en = clip_windows[-1]
        st = max(0.25, wl_st + trans_dur * 0.35)
        # Tránh đè thời gian với opening_title nếu chỉ có 2 clip rất ngắn.
        if open_txt and n_clips == 2:
            st = max(st, clip_windows[0][1] + 0.05)
        en = min(total_dur, max(st + 1.0, min(wl_en, total_dur) - 0.08))
        wrapped = _wrap_ass_lines(close_txt, max_top_chars)
        if wrapped and en > st + 0.2:
            events.append(f"Dialogue: 1,{_fmt_ass_sec(st)},{_fmt_ass_sec(en)},TitleTop,,0,0,0,,{{\\fad(350,350)}}{wrapped}")

    if not events:
        return False

    out_ass_path.write_text("\n".join(header + events) + "\n", encoding="utf-8-sig")
    return True


def _finalize_montage_mp4(
    merged_video: Path,
    total_dur: float,
    has_titles_ass: bool,
    has_orig_audio: bool,
    bgm_path: Path | None,
    voiceover_path: Path | None,
    work_dir: Path,
    output_path: Path,
) -> None:
    """Burn-in `ass=titles.ass` (với `cwd=work_dir`), trộn nhạc nền + tiếng gốc + lồng tiếng AI và xuất MP4 H.264 `yuv420p +faststart`."""
    ffmpeg = get_ffmpeg_exe()
    has_bgm = bgm_path is not None and bgm_path.is_file() and bgm_path.stat().st_size > 0
    has_vo = voiceover_path is not None and voiceover_path.is_file() and voiceover_path.stat().st_size > 0

    if has_bgm:
        # Kiểm tra file nhạc nền có luồng Audio hợp lệ bằng ffmpeg -i.
        probe_bgm = _run([ffmpeg, "-hide_banner", "-i", str(bgm_path)], timeout=30)
        bgm_info = (probe_bgm.stderr or "") + "\n" + (probe_bgm.stdout or "")
        if not re.search(r"Stream\s+#\d+:\d+[^\r\n]*?:\s*Audio:", bgm_info):
            raise ValueError("File nhạc nền không hợp lệ hoặc không chứa kênh âm thanh.")

    before_cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(merged_video.resolve()),
    ]
    next_idx = 1
    bgm_idx: int | None = None
    vo_idx: int | None = None

    if has_bgm and bgm_path is not None:
        bgm_idx = next_idx
        next_idx += 1
        before_cmd.extend([
            "-stream_loop",
            "-1",
            "-t",
            f"{total_dur:.3f}",
            "-i",
            str(bgm_path.resolve()),
        ])

    if has_vo and voiceover_path is not None:
        vo_idx = next_idx
        next_idx += 1
        before_cmd.extend(["-i", str(voiceover_path.resolve())])

    filter_lines: list[str] = []
    if has_titles_ass:
        filter_lines.append("[0:v:0]ass=titles.ass,format=yuv420p[vfinal];")
    else:
        filter_lines.append("[0:v:0]format=yuv420p[vfinal];")

    mix_labels: list[str] = []
    if has_orig_audio or (bgm_idx is None and vo_idx is None):
        filter_lines.append(
            f"[0:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS[aorig];"
        )
        mix_labels.append("[aorig]")

    if bgm_idx is not None:
        # Tự hạ nhạc nền xuống 20% khi có giọng lồng tiếng AI, hoặc giữ 85-90% cho video recap thuần nhạc nền.
        bgm_vol = 0.20 if vo_idx is not None else (0.82 if has_orig_audio else 0.92)
        fade_in_d = min(0.8, round(total_dur * 0.25, 3))
        fade_out_d = min(2.0, round(total_dur * 0.35, 3))
        fade_out_st = max(0.0, round(total_dur - fade_out_d, 3))
        filter_lines.append(
            f"[{bgm_idx}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,volume={bgm_vol:.2f},"
            f"afade=t=in:st=0:d={fade_in_d:.3f},afade=t=out:st={fade_out_st:.3f}:d={fade_out_d:.3f}[abgm];"
        )
        mix_labels.append("[abgm]")

    if vo_idx is not None:
        vo_fade_st = max(0.0, round(total_dur - 0.25, 3))
        filter_lines.append(
            f"[{vo_idx}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"volume=1.10,adelay=250|250,apad,atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={vo_fade_st:.3f}:d=0.25[avo];"
        )
        mix_labels.append("[avo]")

    if len(mix_labels) == 1:
        only = mix_labels[0].strip("[]")
        filter_lines.append(f"[{only}]alimiter=limit=0.96:level=false[afinal]")
    else:
        filter_lines.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.96:level=false[afinal]"
        )

    final_script = work_dir / "final_mix_filter.txt"
    final_script.write_text("\n".join(filter_lines), encoding="utf-8")

    after_cmd = [
        "-map",
        "[vfinal]",
        "-map",
        "[afinal]",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-t",
        f"{total_dur:.3f}",
        "-movflags",
        "+faststart",
        str(output_path.resolve()),
    ]

    # Chạy với cwd=work_dir để `ass=titles.ass` dùng đường dẫn tương đối, không dính lỗi dấu `:` trên Windows.
    proc = _run_with_filter_script(before_cmd, final_script, after_cmd, timeout=900, cwd=work_dir)
    if proc.returncode != 0 or not output_path.exists() or output_path.stat().st_size == 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("FFmpeg xuất MP4 cuối cùng thất bại: " + " | ".join(tail)[:280])


def process_auto_edit_montage_sync(
    clip_entries: list[tuple[Path, str]],
    work_dir: Path,
    bgm_path: Path | None = None,
    voiceover_path: Path | None = None,
    aspect_ratio: str = "16:9",
    clip_duration: float = 4.5,
    transition: str = "fade",
    original_audio_mode: str = "keep_first",
    opening_title: str = "",
    middle_caption: str = "",
    closing_title: str = "",
    voiceover_text: str = "",
    voice_gender: str = "female",
    tts_engine: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Pipeline đồng bộ dựng video Recap / Montage từ 2-15 clip (Bước 1 -> Bước 6). Gọi qua `asyncio.to_thread`."""
    work_dir = Path(work_dir).resolve()
    if bgm_path is not None:
        bgm_path = Path(bgm_path).resolve()
    if voiceover_path is not None:
        voiceover_path = Path(voiceover_path).resolve()
    _register_active_work_dir(work_dir)

    if len(clip_entries) < MIN_MONTAGE_CLIPS or len(clip_entries) > MAX_MONTAGE_CLIPS:
        _cleanup_dir(work_dir)
        _unregister_active_work_dir(work_dir)
        raise ValueError(f"Vui lòng chọn từ {MIN_MONTAGE_CLIPS} đến {MAX_MONTAGE_CLIPS} clip nguồn để ghép video.")

    aspect_key = aspect_ratio if aspect_ratio in ASPECT_PRESETS else "16:9"
    target_w, target_h = ASPECT_PRESETS[aspect_key]
    clip_dur = max(2.0, min(10.0, float(clip_duration)))
    trans_key = transition if transition in VALID_TRANSITIONS else "fade"
    orig_mode = original_audio_mode if original_audio_mode in ORIGINAL_AUDIO_MODES else "keep_first"

    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    short_id = uuid.uuid4().hex[:8]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_filename = f"auto_{stamp}_{short_id}.mp4"
    output_path = VIDEOS_DIR / out_filename

    sem_acquired = False
    job_warnings: list[str] = list(warnings or [])
    try:
        if shutil.disk_usage(VIDEOS_DIR).free < 1024**3:
            raise ValueError("Ổ đĩa còn dưới 1 GB dung lượng trống, hãy dọn bớt video cũ trước khi ghép.")

        if not _FFMPEG_SEMAPHORE.acquire(timeout=_SEMAPHORE_TIMEOUT_SEC):
            raise RuntimeError(_BUSY_ERROR_MSG)
        sem_acquired = True

        deadline = time.monotonic() + _MONTAGE_DEADLINE_SEC

        def _check_deadline() -> None:
            if time.monotonic() > deadline:
                raise RuntimeError("Quá thời gian xử lý tổng (15 phút) khi ghép video Auto-Edit.")

        n_clips = len(clip_entries)
        print(
            f"[Auto-Edit] Bước 1: Chuẩn hóa {n_clips} clip về {target_w}x{target_h} ({aspect_key}), {clip_dur:.1f}s/clip, 30fps...",
            flush=True,
        )
        norm_paths: list[Path] = []
        norm_durs: list[float] = []
        any_orig_audio = False

        for idx, (src_file, orig_name) in enumerate(clip_entries):
            _check_deadline()
            norm_out = work_dir / f"norm_{idx:02d}.mp4"
            dur_i, kept_audio = _normalize_single_clip(
                src_path=Path(src_file).resolve(),
                orig_label=orig_name,
                clip_idx=idx,
                total_clips=n_clips,
                target_w=target_w,
                target_h=target_h,
                target_clip_dur=clip_dur,
                original_audio_mode=orig_mode,
                out_norm_path=norm_out,
            )
            norm_paths.append(norm_out)
            norm_durs.append(dur_i)
            any_orig_audio = any_orig_audio or kept_audio
            print(
                f"[Auto-Edit]   - Clip {idx + 1}/{n_clips} ({orig_name}) -> {dur_i:.2f}s (giữ tiếng gốc={kept_audio})",
                flush=True,
            )

        _check_deadline()
        print(
            f"[Auto-Edit] Bước 2: Ghép nối {n_clips} clip với chuyển cảnh '{trans_key}' bằng filter script...",
            flush=True,
        )
        merged_mp4 = work_dir / "montage_xfade.mp4"
        total_dur, trans_dur, clip_windows = _merge_clips_with_xfade(
            norm_paths=norm_paths,
            clip_durs=norm_durs,
            transition=trans_key,
            work_dir=work_dir,
            out_merged_path=merged_mp4,
        )
        print(
            f"[Auto-Edit] Bước 2: Đã ghép xong ({total_dur:.2f}s, chuyển cảnh={trans_dur:.2f}s).",
            flush=True,
        )

        if voiceover_path is not None and voiceover_path.is_file() and voiceover_path.stat().st_size > 0:
            try:
                vo_dur = probe_audio_duration(voiceover_path)
                if vo_dur > total_dur + 0.5:
                    job_warnings.append(
                        f"Giọng lồng tiếng ({vo_dur:.1f}s) dài hơn video ({total_dur:.1f}s) nên đã được cắt gọn theo độ dài video."
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"[Auto-Edit] Cảnh báo: không đo được thời lượng giọng lồng tiếng: {exc}", flush=True)

        _check_deadline()
        titles_ass = work_dir / "titles.ass"
        has_titles = build_montage_titles_ass(
            play_res_x=target_w,
            play_res_y=target_h,
            total_dur=total_dur,
            trans_dur=trans_dur,
            clip_windows=clip_windows,
            opening_title=opening_title,
            middle_caption=middle_caption,
            closing_title=closing_title,
            out_ass_path=titles_ass,
        )
        if has_titles:
            print(f"[Auto-Edit] Bước 3: Đã tạo file tiêu đề ASS ({target_w}x{target_h}) với hiệu ứng fade mượt.", flush=True)
        else:
            print("[Auto-Edit] Bước 3: Không có tiêu đề tùy chọn -> bỏ qua bước tạo titles.ass.", flush=True)

        _check_deadline()
        print(
            f"[Auto-Edit] Bước 4 & 5: Trộn âm thanh (bgm={bgm_path is not None}, voiceover={voiceover_path is not None}, orig={orig_mode}) & xuất MP4 H.264 yuv420p +faststart...",
            flush=True,
        )
        _finalize_montage_mp4(
            merged_video=merged_mp4,
            total_dur=total_dur,
            has_titles_ass=has_titles,
            has_orig_audio=any_orig_audio,
            bgm_path=bgm_path,
            voiceover_path=voiceover_path,
            work_dir=work_dir,
            output_path=output_path,
        )

        final_info = probe_video_info(output_path)
        final_dur = round(float(final_info["duration"]), 1)

        clean_open = clean_for_display(opening_title, 70)
        clean_close = clean_for_display(closing_title, 70)
        first_stem = clean_for_display(Path(clip_entries[0][1]).stem, 50) or "Montage"
        display_title = clean_open or clean_close or f"Recap {n_clips} clip - {first_stem}"

        summary_tags = [f"{n_clips} clip ({aspect_key})", TRANSITION_LABELS.get(trans_key, trans_key)]
        if bgm_path is not None:
            summary_tags.append("Nhạc nền")
        if voiceover_path is not None:
            summary_tags.append("Lồng tiếng AI" + (" Nam" if voice_gender == "male" else " Nữ"))

        if voiceover_path is not None:
            engine_name = (tts_engine or "edge-tts").strip() or "edge-tts"
            model_tag = f"auto_edit:{engine_name}"
        else:
            model_tag = "auto_edit:montage"
        print(
            f"[Auto-Edit] Bước 6: Hoàn tất '{out_filename}' ({final_dur}s) -> lưu lịch sử & dọn sạch thư mục tạm.",
            flush=True,
        )
        return {
            "filename": out_filename,
            "duration": final_dur,
            "title": display_title,
            "voice": f"auto_edit:{aspect_key}",
            "model_used": model_tag,
            "voice_script": clean_for_display(voiceover_text, 1000) if voiceover_text else "",
            "slides": summary_tags,
            "storyboard": None,
            "revision_history": [],
            "warnings": job_warnings,
        }
    except Exception:
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if sem_acquired:
            _FFMPEG_SEMAPHORE.release()
        try:
            _cleanup_dir(work_dir)
        finally:
            _unregister_active_work_dir(work_dir)
