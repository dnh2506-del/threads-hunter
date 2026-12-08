"""AI Web-Motion Studio (Chặng 1): AI đạo diễn -> TTS 6 persona -> HTML motion -> Playwright Video -> FFmpeg.

Các hàm đồng bộ (blocking) phải được gọi qua asyncio.to_thread để không làm treo Uvicorn Event Loop.
"""

from __future__ import annotations

import asyncio
import html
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

from core.motion_templates import (
    DEFAULT_THEME,
    DEVICE_SCALE,
    LAYOUT_LABELS,
    LAYOUTS,
    THEMES,
    VIEWPORT_H,
    VIEWPORT_W,
    build_timeline_html,
)

BASE_DIR = Path(__file__).resolve().parent.parent
VIDEOS_DIR = BASE_DIR / "static" / "videos"

SCENE_GAP_SEC = 0.25
MAX_INPUT_CHARS = 3000
MAX_URL_CONTEXT_CHARS = 1500
MIN_SCENES, MAX_SCENES = 4, 5
REVISE_MAX_SCENES = 6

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
            page = context.new_page()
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


# ---------------------------------------------------------------- Chuẩn hóa storyboard
def _words(text: str, n: int) -> str:
    return " ".join(clean_for_display(text, 400).split()[:n])


def normalize_storyboard(
    data: dict[str, Any],
    theme_override: str | None = None,
    max_scenes: int = MAX_SCENES,
    min_scenes: int = MIN_SCENES,
    fallback_theme: str = DEFAULT_THEME,
) -> dict[str, Any]:
    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list):
        raise ValueError("Storyboard thiếu danh sách cảnh.")
    blob = json.dumps(data, ensure_ascii=False)
    if _CJK_RE.search(blob):
        raise ValueError("Storyboard lẫn chữ Hán.")

    scenes: list[dict[str, Any]] = []
    for raw in raw_scenes:
        if not isinstance(raw, dict):
            continue
        headline = _words(raw.get("headline"), 10)
        voice = _words(raw.get("voice"), 30)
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
        scenes.append({
            "layout": layout if layout in LAYOUTS else "",
            "voice": voice,
            "headline": headline,
            "subtext": subtext,
            "badge": _words(raw.get("badge"), 4)[:24],
            "items": items,
            "metric_value": clean_for_display(str(raw.get("metric_value") or ""), 12),
            "metric_label": _words(raw.get("metric_label"), 7),
        })
    scenes = scenes[:max_scenes]
    if len(scenes) < min_scenes:
        raise ValueError(f"AI trả về ít hơn {min_scenes} cảnh.")

    # Layout đa dạng, không lặp 2 cảnh liền nhau.
    for i, sc in enumerate(scenes):
        prev = scenes[i - 1]["layout"] if i else None
        used = {s["layout"] for s in scenes[:i]}
        if not sc["layout"] or sc["layout"] == prev:
            pool = [l for l in LAYOUTS if l != prev and l not in used] or [l for l in LAYOUTS if l != prev]
            sc["layout"] = pool[i % len(pool)]
        if sc["layout"] == "stats_counter" and not re.search(r"\d", sc["metric_value"]):
            sc["metric_value"] = "100%"
        sc["id"] = i + 1
    # Cảnh liền kề (sau khi sửa) vẫn phải khác nhau.
    for i in range(1, len(scenes)):
        if scenes[i]["layout"] == scenes[i - 1]["layout"]:
            scenes[i]["layout"] = next(l for l in LAYOUTS if l != scenes[i - 1]["layout"] and (i + 1 >= len(scenes) or l != scenes[i + 1]["layout"]))

    ai_theme = normalize_theme(str(data.get("theme") or ""))
    if theme_override in THEMES:
        theme = theme_override
    elif ai_theme:
        theme = ai_theme
    else:
        theme = fallback_theme if fallback_theme in THEMES else DEFAULT_THEME
    title = _words(data.get("title"), 12) or scenes[0]["headline"]
    return {"title": title, "theme": theme, "scenes": scenes}


def fallback_storyboard(text: str, theme: str | None) -> dict[str, Any]:
    """Kịch bản dựng cục bộ (không AI): chia văn bản thành 4 cảnh theo layout xoay vòng."""
    clean = clean_for_display(text, MAX_INPUT_CHARS)
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()] or [clean or "Video giới thiệu"]
    while len(sents) < 4:
        sents.append(sents[-1])
    n = 4
    step = len(sents) / n
    picks = [sents[int(i * step)] for i in range(n)]
    order = ["hero_hook", "social_cards", "phone_mockup", "cta_outro"]
    scenes = []
    for i, p in enumerate(picks):
        scenes.append({
            "layout": order[i],
            "voice": _words(p, 28),
            "headline": _words(p, 8),
            "subtext": "",
            "badge": ["Mới", "Nổi bật", "Tiện lợi", "Thử ngay"][i],
            "items": [_words(p, 8), _words(sents[(i + 1) % len(sents)], 8)],
            "metric_value": "",
            "metric_label": "",
        })
    return normalize_storyboard({"title": scenes[0]["headline"], "scenes": scenes}, theme)


# ---------------------------------------------------------------- AI Đạo diễn (Gemini -> Groq -> OpenRouter)
_SCHEMA_HELP = f"""Trả về DUY NHẤT một JSON thuần (không markdown, không giải thích), toàn bộ tiếng Việt có dấu, tuyệt đối không dùng tiếng Trung/emoji:
{{
  "title": "tiêu đề video ngắn",
  "theme": "một trong: {', '.join(THEMES)}",
  "scenes": [
    {{
      "id": 1,
      "layout": "một trong: {', '.join(LAYOUTS)}",
      "voice": "lời thoại 10-18 từ tiếng Việt tự nhiên, không hashtag, không link",
      "headline": "tối đa 10 từ",
      "subtext": "tối đa 16 từ",
      "badge": "nhãn ngắn 1-3 từ",
      "items": ["2-3 ý ngắn dưới 10 từ"],
      "metric_value": "con số nổi bật vd 85% hoặc 3x hoặc 10K",
      "metric_label": "mô tả con số, dưới 6 từ"
    }}
  ]
}}
Ý nghĩa layout: hero_hook (mở đầu gây chú ý), search_typing (headline là câu tìm kiếm tự gõ), social_cards (items là 2-3 bài đăng/bình luận), stats_counter (số chạy đếm + biểu đồ), before_after (items[0]=trước/vấn đề, items[1]=sau/giải pháp), phone_mockup (items là thông báo điện thoại), terminal_code (items là dòng log thành công), cta_outro (kêu gọi hành động, đặt cuối)."""

_CREATE_PROMPT = """Bạn là đạo diễn video hoạt họa UI ngắn (TikTok/Reels) tiếng Việt. Hãy dựng storyboard {lo}-{hi} cảnh, mỗi cảnh một layout KHÁC với cảnh liền trước, cảnh đầu nên là hero_hook và cảnh cuối là cta_outro.
{theme_hint}
Nội dung gốc:
\"\"\"{content}\"\"\"
{url_block}
{schema}"""

_REVISE_PROMPT = """Bạn là đạo diễn video hoạt họa UI. Dưới đây là storyboard hiện tại (JSON) và góp ý của người dùng. Chỉ sửa những phần người dùng yêu cầu (đổi layout, đổi màu/phong cách theme, sửa câu thoại, xóa hoặc thêm cảnh); giữ nguyên các cảnh còn lại. Kết quả có 2-{hi} cảnh, không có 2 cảnh liền nhau cùng layout.
4 mã theme hợp lệ (chỉ dùng chính xác 1 trong 4 mã này cho trường "theme"):
- "linear-dark": nền đen tối giản ánh sáng xanh/tím (Linear Dark)
- "cyber-neon": nền tối tím/cyan neon nổi bật (Cyber Neon)
- "apple-light": nền sáng trắng tối giản kiểu Apple (Apple Light)
- "sunset-glow": nền tối ánh cam/hồng hoàng hôn điện ảnh (Sunset Glow)
{theme_hint}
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
    resp = requests.post(url, json=payload, headers=headers, timeout=(3, 10))
    resp.raise_for_status()
    return resp.json()


def _call_ai_chain(
    prompt: str,
    theme_override: str | None,
    max_scenes: int,
    min_scenes: int,
    fallback_theme: str = DEFAULT_THEME,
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
        return normalize_storyboard(_parse_json_obj(text), theme_override, max_scenes, min_scenes, fallback_theme), model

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
    return f'Bắt buộc dùng theme "{theme}".' if theme else "Chọn theme phù hợp nội dung."


def generate_storyboard_with_ai(content: str, theme: str | None) -> tuple[dict[str, Any], str]:
    """Đọc URL (nếu có) rồi nhờ AI viết storyboard. Gọi trong asyncio.to_thread."""
    content = (content or "")[:MAX_INPUT_CHARS]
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
        lo=MIN_SCENES, hi=MAX_SCENES, theme_hint=_theme_hint(theme),
        content=_URL_RE.sub(" ", content).strip() or (url or ""), url_block=url_block, schema=_SCHEMA_HELP,
    )
    return _call_ai_chain(prompt, theme, MAX_SCENES, MIN_SCENES)


def revise_storyboard_with_ai(old: dict[str, Any], instruction: str, theme: str | None = None) -> tuple[dict[str, Any], str]:
    old_theme = normalize_theme(str(old.get("theme") or "")) or DEFAULT_THEME
    req_theme = normalize_theme(theme)
    if req_theme and req_theme != old_theme:
        theme_hint = (
            f'Người dùng đang chọn phong cách "{req_theme}" trên giao diện; '
            "tuy nhiên nếu góp ý bên dưới yêu cầu một phong cách/màu khác thì BẮT BUỘC ưu tiên đổi trường \"theme\" theo góp ý."
        )
        fallback = req_theme
    else:
        theme_hint = (
            "Nếu góp ý yêu cầu đổi màu sắc hoặc phong cách (ví dụ Sunset Glow, Apple Light, Cyber Neon, Linear Dark, tông cam/hồng/tím/sáng/tối...), "
            f'BẮT BUỘC cập nhật trường "theme" sang đúng mã tương ứng. Nếu góp ý không nhắc tới phong cách/màu sắc, giữ nguyên theme "{old_theme}".'
        )
        fallback = old_theme
    prompt = _REVISE_PROMPT.format(
        hi=REVISE_MAX_SCENES, theme_hint=theme_hint,
        storyboard=json.dumps(old, ensure_ascii=False), instruction=instruction[:1200], schema=_SCHEMA_HELP,
    )
    # Không truyền theme_override để ưu tiên tuyệt đối theme mới AI trả về từ góp ý.
    return _call_ai_chain(prompt, None, REVISE_MAX_SCENES, 2, fallback_theme=fallback)


def scene_summary(storyboard: dict[str, Any]) -> str:
    return " • ".join(f"Cảnh {i + 1}: {LAYOUT_LABELS.get(s.get('layout'), s.get('layout', ''))}" for i, s in enumerate(storyboard.get("scenes") or []))


# ---------------------------------------------------------------- Dọn dẹp / an toàn đường dẫn
def clear_video_files() -> int:
    """Xóa mọi file trong static/videos/ (giữ thư mục gốc và .gitkeep, bỏ qua file đang bị khóa)."""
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
