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
import time
import unicodedata
import uuid
import wave
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from PIL import Image, ImageOps

from core.motion_templates import (
    DEFAULT_THEME,
    DEVICE_SCALE,
    LAYOUT_LABELS,
    LAYOUTS,
    OUTRO_STYLES,
    STANDARD_LAYOUTS,
    THEMES,
    UPLOADS_DIR,
    VIEWPORT_H,
    VIEWPORT_W,
    build_timeline_html,
    sanitize_custom_colors,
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
MAX_PRODUCT_IMAGE_DIM = 900
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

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


def _concat_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace("'", r"'\''")


# ---------------------------------------------------------------- TTS 2 tầng
async def _edge_tts_save(text: str, persona: dict[str, str], out: Path) -> None:
    import edge_tts

    last: Exception | None = None
    for attempt in range(3):  # 1 lần + tối đa 2 lần thử lại (lỗi 1006/mạng)
        try:
            comm = edge_tts.Communicate(text, persona["voice"], rate=persona["rate"], pitch=persona["pitch"])
            await asyncio.wait_for(comm.save(str(out)), timeout=30)
            if out.exists() and out.stat().st_size > 0:
                return
            raise RuntimeError("edge-tts trả về file rỗng")
        except Exception as exc:  # noqa: BLE001
            last = exc
            await asyncio.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"edge-tts thất bại: {type(last).__name__}")


def _gtts_save_sync(text: str, out: Path) -> None:
    from gtts import gTTS

    gTTS(text=text, lang="vi").save(str(out))


async def synthesize_scene(text: str, persona: dict[str, str], out: Path) -> str:
    """Tầng 1 edge-tts, tầng 2 gTTS. Trả về tên engine đã dùng."""
    clean = clean_for_tts(text)
    if not clean:
        raise ValueError("Lời thoại rỗng sau khi làm sạch, không thể tạo giọng đọc.")
    try:
        await _edge_tts_save(clean, persona, out)
        return "edge-tts"
    except Exception:  # noqa: BLE001
        pass
    last: Exception | None = None
    for _ in range(2):
        try:
            await asyncio.to_thread(_gtts_save_sync, clean, out)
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

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        video_path: Path | None = None
        try:
            t0 = time.monotonic()
            context = browser.new_context(
                viewport={"width": 720, "height": 1280},
                device_scale_factor=1,
                record_video_dir=str(temp_dir),
                record_video_size={"width": 720, "height": 1280},
            )
            timeout_ms = max(120000, int(total_ms) + 30000)
            context.set_default_timeout(timeout_ms)
            page = context.new_page()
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


def mux_video(webm: Path, master_audio: Path, trim_offset: float, output_path: Path) -> None:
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


def _cleanup_dir(work_dir: Path) -> None:
    for pattern in ("*.html", "*.mp3", "*.webm", "*.wav", "*.txt"):
        for f in work_dir.glob(pattern):
            try:
                f.unlink()
            except PermissionError:
                pass
            except OSError:
                pass
    try:
        shutil.rmtree(work_dir, ignore_errors=True)
    except PermissionError:
        pass


async def render_storyboard(storyboard: dict[str, Any], persona_key: str) -> dict[str, Any]:
    """TTS song song từng cảnh -> master audio -> quay Playwright -> ghép MP4. Trả về filename + duration."""
    scenes = storyboard["scenes"]
    _, persona = resolve_persona(persona_key)
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
    short_id = uuid.uuid4().hex[:8]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"vid_{stamp}_{short_id}.mp4"
    output_path = VIDEOS_DIR / filename
    work_dir = VIDEOS_DIR / f"tmp_{short_id}"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        mp3s = [work_dir / f"scene_{i}.mp3" for i in range(len(scenes))]
        sem = asyncio.Semaphore(4)

        async def one(i: int) -> str:
            async with sem:
                text = scenes[i].get("voice") or scenes[i].get("headline") or ""
                return await synthesize_scene(text, persona, mp3s[i])

        await asyncio.gather(*(one(i) for i in range(len(scenes))))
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
        _cleanup_dir(work_dir)

    return {"filename": filename, "duration": round(total_ms / 1000, 1)}


# ---------------------------------------------------------------- Đọc URL
_URL_FIND_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def extract_url(text: str) -> str | None:
    m = _URL_FIND_RE.search(text or "")
    return m.group(0).rstrip(".,;)]}") if m else None


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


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
    """Tải nhanh HTML (timeout 6s, bỏ script/style) -> title, headings, meta description (<= 1500 ký tự)."""
    host = urlparse(url).hostname or ""
    if not host or not _is_public_host(host):
        raise ValueError("URL không hợp lệ hoặc trỏ tới địa chỉ nội bộ.")
    resp = requests.get(
        url,
        timeout=6,
        headers={"User-Agent": "Mozilla/5.0 (compatible; MotionStudioBot/1.0)", "Accept": "text/html,*/*;q=0.5"},
    )
    resp.raise_for_status()
    raw = resp.content[:600_000].decode(resp.encoding or resp.apparent_encoding or "utf-8", errors="ignore")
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
            im = ImageOps.exif_transpose(raw_im)
            im.load()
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
) -> dict[str, Any]:
    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list):
        raise ValueError("Storyboard thiếu danh sách cảnh.")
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
    )


# ---------------------------------------------------------------- AI Đạo diễn (Gemini -> Groq -> OpenRouter)
_SCHEMA_HELP = f"""Trả về DUY NHẤT một JSON thuần (không markdown, không giải thích), toàn bộ tiếng Việt có dấu, tuyệt đối không dùng tiếng Trung/emoji:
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
Quy tắc trường bổ sung:
- "show_counter": true (mặc định hiển thị số thứ tự cảnh 01 / 05 góc trên phải; đặt false nếu người dùng yêu cầu bỏ/ẩn số trang).
- "show_subtitle": true (mặc định hiển thị hộp phụ đề đáy; đặt false nếu người dùng yêu cầu tắt/bỏ phụ đề).
- "custom_colors": null nếu dùng màu theme chuẩn; nếu người dùng làm video cho thương hiệu có bảng màu đặc trưng (vd nước tăng lực Monster -> {{"bg": "#050505", "accent1": "#95D600", "accent2": "#22c55e"}}), điền object {{"bg": "#...", "accent1": "#...", "accent2": "#..."}} với mã hex hợp lệ.
- "outro_style" (cho cảnh cta_outro): linh hoạt luân phiên 3 kiểu: "pulse_ring" (vòng tròn năng lượng), "minimal_card" (thẻ kính tối giản sang trọng), "kinetic_banner" (biểu ngữ chữ động nổi bật).
Ý nghĩa layout: hero_hook (mở đầu gây chú ý), search_typing (headline là câu tìm kiếm tự gõ), social_cards (items là 2-3 bài đăng/bình luận), stats_counter (số chạy đếm + biểu đồ), before_after (items[0]=trước/vấn đề, items[1]=sau/giải pháp), phone_mockup (items là thông báo điện thoại), terminal_code (items là dòng log thành công), product_showcase (trình diễn ảnh sản phẩm thật kèm image_index 0..2 — CHỈ dùng khi có ảnh sản phẩm đính kèm), cta_outro (kêu gọi hành động, đặt cuối)."""

_CREATE_PROMPT = """Bạn là đạo diễn video hoạt họa UI ngắn (TikTok/Reels) tiếng Việt.
Hãy dựng storyboard từ {lo} đến {hi} cảnh (mặc định 4-5 cảnh ~20 giây nếu người dùng không nêu thời lượng). Nếu người dùng yêu cầu độ dài cụ thể (vd "làm dài 45 giây", "ngắn 15 giây", "1 phút"...), tự quy đổi số cảnh (~4-5 giây/cảnh, 15-20 từ thoại/cảnh) sao cho tổng thời lượng khớp sát yêu cầu.
Mỗi cảnh dùng một layout KHÁC với cảnh liền trước; cảnh đầu nên là hero_hook và cảnh cuối là cta_outro (chọn outro_style đa dạng phù hợp sắc thái nội dung).
{theme_hint}
{product_hint}
Nội dung gốc:
\"\"\"{content}\"\"\"
{url_block}
{schema}"""

_REVISE_PROMPT = """Bạn là đạo diễn video hoạt họa UI. Dưới đây là storyboard hiện tại (JSON) và góp ý của người dùng. Chỉ sửa những phần người dùng yêu cầu (đổi layout, đổi màu/phong cách theme, đổi custom_colors, bật/tắt show_counter hoặc show_subtitle, đổi outro_style, sửa câu thoại, thay đổi thời lượng/thêm hoặc bớt cảnh); giữ nguyên các cảnh và thiết lập còn lại.
Kết quả có từ {lo} đến {hi} cảnh, không có 2 cảnh liền nhau cùng layout. Nếu người dùng yêu cầu đổi thời lượng cụ thể (vd "kéo dài thành 45 giây", "rút gọn 15 giây"), quy đổi ~4-5 giây/cảnh (15-20 từ thoại/cảnh).
Cờ điều khiển quan trọng:
- Nếu góp ý bảo "bỏ số trang", "ẩn số cảnh", "tắt 01/05" -> đặt "show_counter": false (ngược lại "hiện số trang" -> true).
- Nếu góp ý bảo "tắt phụ đề", "bỏ phụ đề", "ẩn chữ dưới đáy" -> đặt "show_subtitle": false (ngược lại "bật phụ đề" -> true).
- Nếu góp ý đổi kiểu màn kết -> đổi "outro_style" của cảnh cta_outro sang một trong: "pulse_ring", "minimal_card", "kinetic_banner".
- Nếu góp ý đổi màu thương hiệu cụ thể -> cập nhật "custom_colors": {{"bg":"#...","accent1":"#...","accent2":"#..."}}; nếu đổi sang 1 trong 4 theme chuẩn mà không cần màu riêng -> đặt "custom_colors": null; nếu không nhắc tới màu sắc -> giữ nguyên custom_colors cũ.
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


def _parse_json_obj(raw: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.IGNORECASE)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if not m:
            raise ValueError("Phản hồi AI không có JSON.")
        data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("JSON không hợp lệ.")
    return data


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    resp = requests.post(url, json=payload, headers=headers, timeout=(5, 30))
    resp.raise_for_status()
    return resp.json()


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
) -> tuple[dict[str, Any], str]:
    """Gemini Flash hiện hành (theo document_ai/web_auditor) -> Groq llama-3.3-70b-versatile -> openrouter/free."""
    load_dotenv(override=True)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    errors: list[str] = []

    def bad(key: str) -> bool:
        return not key or "your_" in key.lower()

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
            ),
            model,
        )

    if not bad(gemini_key):
        for model in ("gemini-4-hydrogen", "gemini-3.6-flash"):
            try:
                body = _post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    {"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                    {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"}},
                )
                parts = (body["candidates"][0].get("content") or {}).get("parts") or []
                return finish("".join(p.get("text", "") for p in parts if isinstance(p, dict)), model)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model}: {type(exc).__name__}")
    else:
        errors.append("thiếu GEMINI_API_KEY")

    if not bad(groq_key):
        try:
            body = _post_json(
                "https://api.groq.com/openai/v1/chat/completions",
                {"Content-Type": "application/json", "Authorization": f"Bearer {groq_key}"},
                {"model": "llama-3.3-70b-versatile", "temperature": 0.7, "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": prompt}]},
            )
            return finish(str(body["choices"][0]["message"]["content"] or ""), "llama-3.3-70b-versatile")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"groq: {type(exc).__name__}")

    if not bad(or_key):
        try:
            body = _post_json(
                "https://openrouter.ai/api/v1/chat/completions",
                {"Content-Type": "application/json", "Authorization": f"Bearer {or_key}"},
                {"model": "openrouter/free", "temperature": 0.7, "messages": [{"role": "user", "content": prompt}]},
            )
            return finish(str(body["choices"][0]["message"]["content"] or ""), "openrouter/free")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"openrouter: {type(exc).__name__}")

    raise RuntimeError("AI đạo diễn thất bại (" + "; ".join(errors) + ").")


def _theme_hint(theme: str | None) -> str:
    if theme:
        return (
            f'Dùng theme nền "{theme}" (nếu nội dung nói về một thương hiệu có màu sắc đặc trưng như Monster/Coca/Shopee..., '
            'có thể bổ sung "custom_colors" phù hợp; nếu không, đặt "custom_colors": null).'
        )
    return "Chọn theme phù hợp nội dung (hoặc điền custom_colors nếu là thương hiệu có bộ màu đặc trưng)."


def _product_hint(count: int) -> str:
    if count > 0:
        max_idx = count - 1
        return (
            f"Người dùng đã đính kèm {count} ảnh sản phẩm thật (chỉ số image_index hợp lệ từ 0 đến {max_idx}). "
            f'Hãy tự động bố trí 1-2 cảnh dùng layout "product_showcase" kèm trường "image_index" (0..{max_idx}) để khoe ảnh sản phẩm thật.'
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
    return _call_ai_chain(
        prompt,
        theme_override=theme,
        max_scenes=MAX_SCENES,
        min_scenes=MIN_SCENES,
        product_images=valid_images,
        ensure_product_scene=True,
    )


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

    if req_theme and req_theme != old_theme:
        theme_hint = (
            f'Người dùng đang chọn phong cách "{req_theme}" trên giao diện; '
            'tuy nhiên nếu góp ý bên dưới yêu cầu một phong cách/màu khác thì BẮT BUỘC ưu tiên đổi trường "theme" (và "custom_colors" nếu là màu thương hiệu) theo góp ý.'
        )
        fallback = req_theme
    else:
        theme_hint = (
            "Nếu góp ý yêu cầu đổi màu sắc hoặc phong cách (ví dụ Sunset Glow, Apple Light, Cyber Neon, Linear Dark, tông cam/hồng/tím/sáng/tối...), "
            f'BẮT BUỘC cập nhật trường "theme" (và "custom_colors" nếu đổi màu thương hiệu). Nếu góp ý không nhắc tới phong cách/màu sắc, giữ nguyên theme "{old_theme}".'
        )
        fallback = old_theme

    # Không đưa đường dẫn/dữ liệu ảnh vào JSON prompt LLM — chỉ báo số lượng ảnh hợp lệ.
    board_for_llm = {k: v for k, v in old.items() if k != "product_images"}
    prompt = _REVISE_PROMPT.format(
        lo=REVISE_MIN_SCENES,
        hi=REVISE_MAX_SCENES,
        theme_hint=theme_hint,
        product_hint=_product_hint(len(old_images)),
        storyboard=json.dumps(board_for_llm, ensure_ascii=False),
        instruction=instruction[:1200],
        schema=_SCHEMA_HELP,
    )
    # Không truyền theme_override để ưu tiên tuyệt đối theme mới AI trả về từ góp ý.
    return _call_ai_chain(
        prompt,
        theme_override=None,
        max_scenes=REVISE_MAX_SCENES,
        min_scenes=REVISE_MIN_SCENES,
        fallback_theme=fallback,
        product_images=old_images,
        default_show_counter=old_show_counter,
        default_show_subtitle=old_show_subtitle,
        default_custom_colors=old_custom_colors,
    )


def scene_summary(storyboard: dict[str, Any]) -> str:
    return " • ".join(f"Cảnh {i + 1}: {LAYOUT_LABELS.get(s.get('layout'), s.get('layout', ''))}" for i, s in enumerate(storyboard.get("scenes") or []))


# ---------------------------------------------------------------- Dọn dẹp / an toàn đường dẫn
def _clear_dir_contents(directory: Path) -> int:
    removed = 0
    if not directory.exists():
        return 0
    for item in directory.iterdir():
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


def clear_video_files() -> int:
    """Xóa mọi file trong static/videos/ và static/uploads/ (giữ thư mục gốc và .gitkeep, an toàn Windows)."""
    removed = _clear_dir_contents(VIDEOS_DIR)
    _clear_dir_contents(UPLOADS_DIR)
    return removed


def safe_video_path(filename: str) -> Path | None:
    name = os.path.basename(filename or "")
    if not name or name != filename or not name.lower().endswith(".mp4"):
        return None
    path = VIDEOS_DIR / name
    return path if path.is_file() else None
