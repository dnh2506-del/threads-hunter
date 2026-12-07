"""TikTok hunter: săn video viral & bắt nỗi đau/nhu cầu qua real Chrome (Playwright sync API).

Lưu ý: dùng `sync_playwright` và PHẢI được gọi trong thread riêng (asyncio.to_thread)
để tránh NotImplementedError của asyncio subprocess trên Windows.
"""

import os
import random
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from dotenv import load_dotenv
from playwright.sync_api import Page, sync_playwright

from platforms.threads import PAIN_KEYWORDS, parse_like_count

TIKTOK_URL = "https://www.tiktok.com"
DEFAULT_TIKTOK_PROFILE = "C:/tiktok_profile"
DEFAULT_VIRAL_LIKES = 1000
# Khi lưới kết quả không hiện tim, dùng lượt xem làm tín hiệu viral (>= ngưỡng tim × hệ số).
VIEWS_PER_LIKE_FACTOR = 20

TIKTOK_PAIN_KEYWORDS = tuple(PAIN_KEYWORDS) + (
    "làm thế nào",
    "làm như nào",
    "cách nào",
    "ở đâu",
    "giúp mình",
    "giúp em",
    "ai chỉ",
    "mua ở đâu",
    "bao nhiêu tiền",
    "bị lỗi",
    "không biết",
    "how to",
    "how do i",
    "anyone know",
    "any app",
    "where to",
    "help me",
)


class TikTokBlockedError(RuntimeError):
    """TikTok hiện captcha / chặn truy cập."""


CAPTCHA_HEADLESS_MESSAGE = (
    "TikTok đang hiện captcha/chặn khi chạy ẩn. Hãy bật công tắc "
    "“Hiện cửa sổ trình duyệt” rồi săn lại để tự xác minh tay 1 lần."
)
CAPTCHA_TIMEOUT_MESSAGE = (
    "TikTok vẫn yêu cầu xác minh sau khi chờ. Hãy hoàn tất captcha trong cửa sổ Chrome rồi săn lại."
)

_CAPTCHA_JS = """
() => {
  const sel = '#captcha-verify-container, .captcha_verify_container, .captcha-verify-container, '
    + '[class*="captcha-container"], [id*="captcha_container"], [class*="secsdk-captcha"], '
    + 'iframe[src*="captcha"]';
  if (document.querySelector(sel)) return true;
  const t = (document.body?.innerText || '').slice(0, 4000).toLowerCase();
  return /drag the slider|verify to continue|xác minh để tiếp tục|kéo thanh trượt|select 2 objects|puzzle piece/.test(t);
}
"""

_NEEDS_ACTION_JS = """
() => {
  if (document.querySelector('a[href*="/video/"]')) return false;
  const loginSel = '#loginContainer, [data-e2e="login-modal"], [id*="login-modal"]';
  if (document.querySelector(loginSel)) return true;
  const t = (document.body?.innerText || '').slice(0, 4000).toLowerCase();
  return /đã xảy ra lỗi|something went wrong|đăng nhập vào tiktok|log in to tiktok|login to tiktok|đăng nhập để|log in to continue/.test(t);
}
"""

_API_PATTERNS = (
    "/api/explore/item_list",
    "/api/search/general/full",
    "/api/search/item/full",
    "/api/recommend/item_list",
)

_EXTRACT_VIDEOS_JS = """
() => {
  const linkRe = /\\/@([^/?#]+)\\/video\\/(\\d+)/;
  const countOnlyRe = /^[\\d.,]+\\s*(?:[kmbn]|triệu|nghìn|ngàn)?$/i;
  const metricRe = /\\b\\d+(?:[.,]\\d+)?\\s*[kmb]\\b|\\b\\d{1,3}(?:[.,]\\d{3})+\\b/i;

  const videoIdsIn = (el) => {
    const ids = new Set();
    for (const a of el.querySelectorAll('a[href*="/video/"]')) {
      const m = (a.getAttribute('href') || '').match(linkRe);
      if (m) ids.add(m[2]);
    }
    return ids.size;
  };
  const pick = (box, sels) => {
    for (const s of sels) {
      const el = box.querySelector(s);
      const txt = (el?.innerText || el?.textContent || '').trim();
      if (txt) return txt;
    }
    return '';
  };

  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/video/"]')) {
    const m = (a.getAttribute('href') || '').match(linkRe);
    if (!m || seen.has(m[2])) continue;
    seen.add(m[2]);

    let box = a;
    for (let i = 0; i < 6 && box.parentElement; i++) {
      if (videoIdsIn(box.parentElement) > 1) break;
      box = box.parentElement;
    }

    let desc = (a.querySelector('img[alt]')?.getAttribute('alt') || '').trim();
    if (!desc) desc = (box.querySelector('img[alt]')?.getAttribute('alt') || '').trim();
    if (!desc) {
      desc = pick(box, [
        '[data-e2e="search-card-desc"]', '[data-e2e="explore-card-desc"]',
        '[data-e2e="search-card-video-caption"]', '[data-e2e*="caption"]',
        '[data-e2e*="video-desc"]', '[data-e2e*="desc"]'
      ]);
    }
    if (!desc) {
      const lines = (box.innerText || '').split(/\\n+/).map(s => s.trim()).filter(Boolean);
      const textLine = lines.find(s => s.length >= 6 && !countOnlyRe.test(s) && !s.startsWith('@'));
      if (textLine) desc = textLine.slice(0, 300);
    }
    if (desc && countOnlyRe.test(desc)) desc = '';

    let likesRaw = pick(box, ['[data-e2e*="like-count"]', '[data-e2e*="likes"]']);
    const viewsRaw = pick(box, ['[data-e2e="video-views"]', '[data-e2e*="views"]']);
    const commentsRaw = pick(box, ['[data-e2e*="comment-count"]', '[data-e2e*="comments"]']);

    if (!likesRaw) {
      for (const st of box.querySelectorAll('strong')) {
        const t = (st.innerText || st.textContent || '').trim();
        if (t && metricRe.test(t)) {
          likesRaw = t.match(metricRe)[0];
          break;
        }
      }
    }
    if (!likesRaw) {
      const boxMatch = (box.innerText || '').match(metricRe);
      if (boxMatch) likesRaw = boxMatch[0];
    }

    out.push({
      video_id: m[2],
      author: m[1],
      description: desc,
      views_raw: viewsRaw || likesRaw,
      likes_raw: likesRaw,
      comments_raw: commentsRaw,
    });
  }
  return out;
}
"""


def get_tiktok_profile_dir() -> Path:
    load_dotenv()
    raw = os.getenv("TIKTOK_PROFILE_PATH", "").strip()
    return Path(raw or DEFAULT_TIKTOK_PROFILE)


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _safe_int(val: Any) -> int:
    try:
        return max(0, int(float(val)))
    except (TypeError, ValueError):
        return 0


def _format_compact_count(count: int) -> str:
    if count <= 0:
        return ""
    if count >= 1_000_000_000:
        return f"{count / 1_000_000_000:.1f}B".replace(".0B", "B")
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M".replace(".0M", "M")
    if count >= 1_000:
        return f"{count / 1_000:.1f}K".replace(".0K", "K")
    return str(count)


def _extract_items_from_api_payload(payload: Any) -> list[dict[str, Any]]:
    """Trích xuất danh sách video từ JSON API của TikTok (/explore, /search, /recommend)."""
    if not isinstance(payload, dict):
        return []
    raw_items: list[dict[str, Any]] = []
    if isinstance(payload.get("itemList"), list):
        raw_items.extend(x for x in payload["itemList"] if isinstance(x, dict))
    if isinstance(payload.get("data"), list):
        for entry in payload["data"]:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item") if isinstance(entry.get("item"), dict) else entry
            if item.get("id") and item.get("author"):
                raw_items.append(item)

    parsed: list[dict[str, Any]] = []
    for item in raw_items:
        video_id = str(item.get("id") or "").strip()
        if not video_id:
            continue
        author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
        author = str(author_obj.get("uniqueId") or author_obj.get("unique_id") or "unknown").strip()
        stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
        if not stats and isinstance(item.get("statsV2"), dict):
            stats = item["statsV2"]
        likes = _safe_int(stats.get("diggCount"))
        comments = _safe_int(stats.get("commentCount"))
        plays = _safe_int(stats.get("playCount"))
        parsed.append(
            {
                "video_id": video_id,
                "author": author,
                "description": str(item.get("desc") or "").strip(),
                "likes": likes,
                "comments_count": comments,
                "views_raw": _format_compact_count(plays),
            }
        )
    return parsed


class TikTokHunter:
    """Săn video TikTok: viral (tim) & nỗi đau/nhu cầu (caption)."""

    platform_name = "tiktok"

    def __init__(
        self,
        viral_threshold: int = DEFAULT_VIRAL_LIKES,
        pain_keywords: tuple[str, ...] = TIKTOK_PAIN_KEYWORDS,
    ) -> None:
        self.viral_threshold = max(0, int(viral_threshold))
        self.pain_keywords = tuple(kw.lower() for kw in pain_keywords)

    def classify_video(self, raw: dict[str, Any], keyword: str | None = None) -> dict[str, Any] | None:
        video_id = str(raw.get("video_id") or "").strip()
        if not video_id:
            return None
        author = str(raw.get("author") or "unknown").strip()
        description = _clean_text(str(raw.get("description") or ""))
        likes = (
            int(raw["likes"])
            if isinstance(raw.get("likes"), (int, float))
            else parse_like_count(str(raw.get("likes_raw") or ""))
        )
        comments = (
            int(raw["comments_count"])
            if isinstance(raw.get("comments_count"), (int, float))
            else parse_like_count(str(raw.get("comments_raw") or ""))
        )
        views_text = _clean_text(str(raw.get("views_raw") or ""))
        views = parse_like_count(views_text)

        is_viral = likes >= self.viral_threshold or (
            likes == 0 and views > 0 and views >= self.viral_threshold * VIEWS_PER_LIKE_FACTOR
        )
        lowered = description.lower()
        pain_hits = [kw for kw in self.pain_keywords if kw in lowered]
        is_pain = bool(pain_hits)

        # Có keyword -> giữ mọi video tìm thấy; trending -> chỉ giữ viral hoặc nỗi đau.
        if not keyword and not is_viral and not is_pain:
            return None

        return {
            "platform": self.platform_name,
            "video_id": video_id,
            "author": author,
            "description": description or "[Video không có caption]",
            "video_url": f"{TIKTOK_URL}/@{author}/video/{video_id}",
            "likes": likes,
            "comments_count": comments,
            "views_text": views_text,
            "is_viral": is_viral,
            "is_pain_point": is_pain,
            "matched_keywords": pain_hits + ([f"Tìm kiếm: {keyword}"] if keyword else []),
        }

    @staticmethod
    def _is_blocked(page: Page) -> bool:
        try:
            return bool(page.evaluate(_CAPTCHA_JS))
        except Exception:
            return False

    @staticmethod
    def _has_videos(page: Page) -> bool:
        try:
            return page.query_selector('a[href*="/video/"]') is not None
        except Exception:
            return False

    @staticmethod
    def _needs_user_action(page: Page) -> bool:
        try:
            return bool(page.evaluate(_NEEDS_ACTION_JS))
        except Exception:
            return False

    def _wait_for_videos_manual(self, page: Page, on_status: Callable[[str], None] | None) -> None:
        if self._has_videos(page):
            return
        if on_status:
            on_status(
                "TikTok báo lỗi hoặc yêu cầu đăng nhập — hãy bấm Đăng nhập hoặc tải lại trang (F5) "
                "trong cửa sổ Chrome (chờ tối đa 3 phút)..."
            )
        print("⏸️  Đang chờ người dùng đăng nhập / tải lại trang (F5) tối đa 3 phút...")
        deadline = time.time() + 180
        while time.time() < deadline:
            time.sleep(2)
            if self._has_videos(page):
                time.sleep(1.5)
                return
        raise TikTokBlockedError(
            "Hết 3 phút chờ nhưng TikTok vẫn chưa hiển thị video. Vui lòng thử lại."
        )

    def _handle_captcha(self, page: Page, headless: bool, on_status: Callable[[str], None] | None) -> None:
        if not self._is_blocked(page):
            return
        if headless:
            raise TikTokBlockedError(CAPTCHA_HEADLESS_MESSAGE)
        if on_status:
            on_status("TikTok hỏi captcha — hãy kéo/giải tay trong cửa sổ Chrome (chờ tối đa 3 phút)...")
        deadline = time.time() + 180
        while time.time() < deadline:
            time.sleep(2)
            if not self._is_blocked(page):
                time.sleep(2)
                return
        raise TikTokBlockedError(CAPTCHA_TIMEOUT_MESSAGE)

    def hunt(
        self,
        keyword: str | None = None,
        scroll_count: int = 3,
        headless: bool = True,
        on_match: Callable[[dict[str, Any]], None] | None = None,
        on_progress: Callable[[int, int, int], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Chạy đồng bộ (blocking). Gọi qua asyncio.to_thread từ FastAPI."""
        keyword = (keyword or "").strip() or None
        scroll_count = max(1, int(scroll_count))
        target_url = (
            f"{TIKTOK_URL}/search?q={quote(keyword)}" if keyword else f"{TIKTOK_URL}/explore"
        )
        profile = get_tiktok_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)

        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile),
            "channel": "chrome",
            "headless": headless,
            "viewport": {"width": 1280, "height": 860},
            "locale": "vi-VN",
            "chromium_sandbox": True,  # giữ sandbox, không thêm --no-sandbox
            "args": ["--disable-blink-features=AutomationControlled"],
            "ignore_default_args": ["--enable-automation"],
        }

        matched: list[dict[str, Any]] = []
        seen: set[str] = set()
        api_items: dict[str, dict[str, Any]] = {}

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
            try:
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(30_000)

                def _on_response(response: Any) -> None:
                    try:
                        if response.status != 200:
                            return
                        url = response.url
                        if not any(pat in url for pat in _API_PATTERNS):
                            return
                        data = response.json()
                        for item in _extract_items_from_api_payload(data):
                            api_items[item["video_id"]] = item
                    except Exception:
                        pass

                page.on("response", _on_response)
                if on_status:
                    on_status("Đang mở TikTok...")
                page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
                page.wait_for_timeout(random.randint(2500, 4000))
                self._handle_captcha(page, headless, on_status)

                if not headless and self._needs_user_action(page):
                    self._wait_for_videos_manual(page, on_status)
                elif not self._has_videos(page) and not api_items:
                    try:
                        page.wait_for_selector('a[href*="/video/"]', timeout=15_000)
                    except Exception:
                        self._handle_captcha(page, headless, on_status)
                        if not headless and not self._has_videos(page) and not api_items:
                            self._wait_for_videos_manual(page, on_status)
                        elif not self._has_videos(page) and not api_items:
                            print("⚠️  TikTok chưa hiện video — có thể cần đăng nhập/xác minh.")

                for step in range(1, scroll_count + 1):
                    dom_count = 0
                    try:
                        dom_count = int(
                            page.evaluate("() => document.querySelectorAll('a[href*=\"/video/\"]').length")
                        )
                    except Exception:
                        pass

                    merged: dict[str, dict[str, Any]] = dict(api_items)
                    dom_videos: list[dict[str, Any]] = []
                    if len(api_items) < dom_count or not api_items:
                        dom_videos = page.evaluate(_EXTRACT_VIDEOS_JS)
                        for dv in dom_videos:
                            vid = str(dv.get("video_id") or "").strip()
                            if vid and vid not in merged:
                                merged[vid] = dv

                    for raw in merged.values():
                        video = self.classify_video(raw, keyword)
                        if not video or video["video_id"] in seen:
                            continue
                        seen.add(video["video_id"])
                        matched.append(video)
                        if on_match:
                            on_match(video)
                    if on_progress:
                        on_progress(step, scroll_count, len(matched))
                    print(
                        f"📜 TikTok cuộn {step}/{scroll_count} | API: {len(api_items)} | "
                        f"DOM: {len(dom_videos)} | Trúng: {len(matched)}"
                    )
                    if step < scroll_count:
                        page.evaluate(
                            "y => window.scrollBy({ top: y, behavior: 'smooth' })",
                            random.randint(800, 1400),
                        )
                        page.wait_for_timeout(random.randint(2000, 4000))
                        self._handle_captcha(page, headless, on_status)
            finally:
                try:
                    context.close()
                except Exception:
                    pass
        return matched
