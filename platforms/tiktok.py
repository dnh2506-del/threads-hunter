"""TikTok hunter: săn video viral & bắt nỗi đau/nhu cầu qua real Chrome (Playwright sync API).

Lưu ý: dùng `sync_playwright` và PHẢI được gọi trong thread riêng (asyncio.to_thread)
để tránh NotImplementedError của asyncio subprocess trên Windows.
"""

from collections.abc import Iterable
import logging
import math
import os
import random
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError, Page, sync_playwright

from platforms.threads import PAIN_KEYWORDS, parse_like_count

logger = logging.getLogger(__name__)

TIKTOK_URL = "https://www.tiktok.com"
DEFAULT_TIKTOK_PROFILE = "C:/tiktok_profile"
DEFAULT_VIRAL_LIKES = 1000
# Khi lưới kết quả không hiện tim, dùng lượt xem làm tín hiệu viral (>= ngưỡng tim × hệ số).
VIEWS_PER_LIKE_FACTOR = 20

MAX_SCROLLS = 50
DEFAULT_DEADLINE_S = 180.0
MAX_POSTS_DEFAULT = 200
MAX_METRIC_COUNT = 10_000_000_000

_PROFILE_LOCK = threading.Lock()
_PROFILE_LOCK_TIMEOUT_S = 1.5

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
LOGIN_HEADLESS_MESSAGE = (
    "TikTok yêu cầu đăng nhập hoặc xác minh khi chạy ẩn. Hãy bật công tắc "
    "“Hiện cửa sổ trình duyệt” rồi đăng nhập/săn lại."
)
PAGE_CLOSED_MESSAGE = "Trình duyệt TikTok đã bị đóng."

_CAPTCHA_JS = """
() => {
  const sel = '#captcha-verify-container, .captcha_verify_container, .captcha-verify-container, '
    + '[class*="captcha-container"], [id*="captcha_container"], [class*="secsdk-captcha"], '
    + 'iframe[src*="captcha"]';
  if (document.querySelector(sel)) return true;

  const captchaTextRe = /drag the slider|verify to continue|xác minh để tiếp tục|kéo thanh trượt|select 2 objects|puzzle piece/i;
  const overlaySel = '[role="dialog"], [aria-modal="true"], [class*="modal"], [class*="overlay"], [class*="captcha"], [id*="captcha"]';
  for (const el of document.querySelectorAll(overlaySel)) {
    const txt = (el.innerText || '').slice(0, 2000);
    if (txt && captchaTextRe.test(txt)) return true;
  }

  if (!document.querySelector('a[href*="/video/"]')) {
    const bodyText = (document.body?.innerText || '').slice(0, 4000);
    if (captchaTextRe.test(bodyText)) return true;
  }
  return false;
}
"""

_NEEDS_ACTION_JS = """
() => {
  const isVisible = (el) => {
    if (!el || el.hidden) return false;
    if (el.getAttribute && el.getAttribute('aria-hidden') === 'true') return false;
    if (typeof window !== 'undefined' && window.getComputedStyle) {
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
        return false;
      }
    }
    return true;
  };

  const loginSel = '#loginContainer, [data-e2e="login-modal"], [id*="login-modal"], [class*="login-modal"]';
  for (const el of document.querySelectorAll(loginSel)) {
    if (isVisible(el)) return true;
  }

  const loginTextRe = /đăng nhập vào tiktok|log in to tiktok|login to tiktok|đăng nhập để|log in to continue/i;
  for (const dlg of document.querySelectorAll('[role="dialog"], [aria-modal="true"]')) {
    if (!isVisible(dlg)) continue;
    const txt = (dlg.innerText || '').slice(0, 2000);
    if (txt && loginTextRe.test(txt)) return true;
  }

  if (document.querySelector('a[href*="/video/"]')) return false;

  const bodyText = (document.body?.innerText || '').slice(0, 4000);
  return /đã xảy ra lỗi|something went wrong|đăng nhập vào tiktok|log in to tiktok|login to tiktok|đăng nhập để|log in to continue/i.test(bodyText);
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
  const countOnlyRe = /^\\s*[\\d.,]+\\s*(?:triệu|nghìn|ngàn|tỷ|tỉ|tr|[kmbn])?\\s*$/iu;
  const stopTags = new Set(['MAIN', 'BODY', 'HTML', 'HEADER', 'NAV']);
  const cardSel = '[data-e2e*="item-card"], [data-e2e*="search-card"], [data-e2e*="video-item"], article';
  const likeLabelRe = /(?:^|[^\\p{L}])(?:like|likes|thích|lượt thích|tim)(?:$|[^\\p{L}])/iu;
  const excludeLabelRe = /comment|bình luận|view|lượt xem|share|chia sẻ|bookmark|save|lưu|favorite/iu;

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

  const pickLikeByAria = (box) => {
    const candidates = box.querySelectorAll('button[aria-label], [role="button"][aria-label], [aria-label]');
    for (const el of candidates) {
      const label = (el.getAttribute('aria-label') || '').trim();
      if (!label || !likeLabelRe.test(label) || excludeLabelRe.test(label)) continue;
      const texts = [
        el.innerText,
        el.textContent,
        el.nextElementSibling?.innerText,
        el.nextElementSibling?.textContent,
        label,
      ];
      for (const raw of texts) {
        const cleaned = (raw || '').trim();
        if (cleaned && /\\d/.test(cleaned)) return cleaned;
      }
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
    for (let i = 0; i < 4 && box.parentElement; i++) {
      const parent = box.parentElement;
      if (stopTags.has(parent.tagName)) break;
      if ((parent.getAttribute('role') || '').toLowerCase() === 'main') break;
      if (parent.querySelector('header, nav')) break;
      if (videoIdsIn(parent) > 1) break;
      if (parent.querySelectorAll(cardSel).length > 1) break;
      if (box !== a && (parent.innerText || '').length > 2500) break;
      box = parent;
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
    if (!likesRaw) likesRaw = pickLikeByAria(box);
    const viewsRaw = pick(box, ['[data-e2e="video-views"]', '[data-e2e*="views"]']);
    const commentsRaw = pick(box, ['[data-e2e*="comment-count"]', '[data-e2e*="comments"]']);

    out.push({
      video_id: m[2],
      author: m[1],
      description: desc,
      views_raw: viewsRaw,
      likes_raw: likesRaw,
      comments_raw: commentsRaw,
    });
  }
  return out;
}
"""


def _safe_log(msg: str) -> None:
    """In log an toàn trên console Windows (bao gồm cp1252) mà không văng UnicodeEncodeError."""
    logger.info("%s", msg)
    try:
        print(msg, flush=True)
        return
    except UnicodeEncodeError:
        pass
    except Exception:
        pass

    encoding = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        safe_msg = msg.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe_msg, flush=True)
    except Exception:
        ascii_msg = msg.encode("ascii", errors="replace").decode("ascii", errors="replace")
        try:
            print(ascii_msg, flush=True)
        except Exception:
            pass


def get_tiktok_profile_dir() -> Path:
    load_dotenv()
    raw = os.getenv("TIKTOK_PROFILE_PATH", "").strip()
    return Path(raw or DEFAULT_TIKTOK_PROFILE)


def _clean_text(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text or "")
    return re.sub(r"\s+", " ", normalized).strip()


def _normalize_for_match(text: str) -> str:
    """Chuẩn hóa văn bản (bỏ dấu tiếng Việt, đ->d) để khớp từ khóa không phân biệt dấu."""
    decomposed = unicodedata.normalize("NFD", unicodedata.normalize("NFC", text or ""))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    lowered = stripped.lower().replace("đ", "d")
    return re.sub(r"\s+", " ", lowered).strip()


def _safe_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return min(MAX_METRIC_COUNT, max(0, val))
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(num):
        return 0
    try:
        return min(MAX_METRIC_COUNT, max(0, int(num)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _format_compact_count(count: int) -> str:
    count = _safe_int(count)
    if count <= 0:
        return ""
    if count < 1_000:
        return str(count)
    tiers: tuple[tuple[int, str, str | None], ...] = (
        (1_000_000_000, "B", None),
        (1_000_000, "M", "B"),
        (1_000, "K", "M"),
    )
    for scale, suffix, next_suffix in tiers:
        if count >= scale:
            tenths = (count * 10 + scale // 2) // scale
            if tenths >= 10_000 and next_suffix is not None:
                return f"1{next_suffix}"
            whole, frac = divmod(tenths, 10)
            return f"{whole}{suffix}" if frac == 0 else f"{whole}.{frac}{suffix}"
    return str(count)


def _is_target_closed_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    closed_markers = (
        "target closed",
        "page closed",
        "browser has been closed",
        "context or browser has been closed",
        "has been closed",
    )
    if any(marker in msg for marker in closed_markers):
        return True
    return isinstance(exc, PlaywrightError) and "closed" in msg


def _is_page_closed(page: Page) -> bool:
    checker = getattr(page, "is_closed", None)
    if not callable(checker):
        return False
    try:
        return bool(checker())
    except Exception:
        return True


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
            if item.get("id") and any(
                item.get(k) is not None for k in ("author", "desc", "stats", "statsV2")
            ):
                raw_items.append(item)

    parsed: list[dict[str, Any]] = []
    for item in raw_items:
        video_id = str(item.get("id") or "").strip()
        if not video_id:
            continue

        raw_author = item.get("author")
        if isinstance(raw_author, dict):
            author = str(
                raw_author.get("uniqueId")
                or raw_author.get("unique_id")
                or raw_author.get("nickname")
                or ""
            ).strip()
        elif isinstance(raw_author, str):
            author = raw_author.strip()
        else:
            author = ""
        author = author.lstrip("@").strip() or "unknown"

        stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
        stats_v2 = item.get("statsV2") if isinstance(item.get("statsV2"), dict) else {}

        def _pick_stat(key: str) -> int:
            primary = _safe_int(stats.get(key))
            if primary > 0:
                return primary
            return _safe_int(stats_v2.get(key))

        likes = _pick_stat("diggCount")
        comments = _pick_stat("commentCount")
        plays = _pick_stat("playCount")

        parsed.append(
            {
                "video_id": video_id,
                "author": author,
                "description": _clean_text(str(item.get("desc") or "")),
                "likes": likes,
                "comments_count": comments,
                "views": plays,
                "views_raw": _format_compact_count(plays),
            }
        )
    return parsed


def _raw_numeric(item: dict[str, Any], num_key: str, raw_key: str) -> int:
    val = item.get(num_key)
    num = _safe_int(val) if val is not None and not isinstance(val, bool) else 0
    if num == 0 and item.get(raw_key):
        num = _safe_int(parse_like_count(str(item.get(raw_key) or "")))
    return num


def _merge_raw_item(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Gộp dữ liệu video từ API/DOM mà không làm mất thông tin đầy đủ bởi payload slim."""
    merged = dict(existing)

    existing_author = str(existing.get("author") or "").strip()
    incoming_author = str(incoming.get("author") or "").strip()
    if incoming_author and incoming_author != "unknown":
        if not existing_author or existing_author == "unknown":
            merged["author"] = incoming_author

    existing_desc = _clean_text(str(existing.get("description") or ""))
    incoming_desc = _clean_text(str(incoming.get("description") or ""))
    if incoming_desc and len(incoming_desc) >= len(existing_desc):
        merged["description"] = incoming_desc
    elif existing_desc:
        merged["description"] = existing_desc

    existing_likes = _raw_numeric(existing, "likes", "likes_raw")
    incoming_likes = _raw_numeric(incoming, "likes", "likes_raw")
    best_likes = max(existing_likes, incoming_likes)
    if best_likes > 0 or "likes" in existing or "likes" in incoming:
        merged["likes"] = best_likes
    if incoming.get("likes_raw") and (incoming_likes >= existing_likes or not existing.get("likes_raw")):
        merged["likes_raw"] = str(incoming["likes_raw"]).strip()

    existing_comments = _raw_numeric(existing, "comments_count", "comments_raw")
    incoming_comments = _raw_numeric(incoming, "comments_count", "comments_raw")
    best_comments = max(existing_comments, incoming_comments)
    if best_comments > 0 or "comments_count" in existing or "comments_count" in incoming:
        merged["comments_count"] = best_comments
    if incoming.get("comments_raw") and (
        incoming_comments >= existing_comments or not existing.get("comments_raw")
    ):
        merged["comments_raw"] = str(incoming["comments_raw"]).strip()

    existing_views = _raw_numeric(existing, "views", "views_raw")
    incoming_views = _raw_numeric(incoming, "views", "views_raw")
    best_views = max(existing_views, incoming_views)
    if best_views > 0 or "views" in existing or "views" in incoming:
        merged["views"] = best_views

    existing_views_raw = _clean_text(str(existing.get("views_raw") or ""))
    incoming_views_raw = _clean_text(str(incoming.get("views_raw") or ""))
    if best_views > 0:
        if incoming_views >= existing_views and incoming_views_raw:
            merged["views_raw"] = incoming_views_raw
        elif existing_views_raw:
            merged["views_raw"] = existing_views_raw
        else:
            merged["views_raw"] = _format_compact_count(best_views)
    elif incoming_views_raw and not existing_views_raw:
        merged["views_raw"] = incoming_views_raw

    return merged


class TikTokHunter:
    """Săn video TikTok: viral (tim) & nỗi đau/nhu cầu (caption)."""

    platform_name = "tiktok"

    def __init__(
        self,
        viral_threshold: int = DEFAULT_VIRAL_LIKES,
        pain_keywords: tuple[str, ...] | Iterable[str] | str = TIKTOK_PAIN_KEYWORDS,
    ) -> None:
        self.viral_threshold = max(1, int(viral_threshold))
        if isinstance(pain_keywords, str):
            raw_keywords: Iterable[str] = (pain_keywords,)
        else:
            raw_keywords = pain_keywords

        normalized_kws: list[str] = []
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for kw in raw_keywords:
            cleaned_kw = unicodedata.normalize("NFC", str(kw)).strip().lower()
            if not cleaned_kw:
                continue
            normalized_kws.append(cleaned_kw)
            norm_kw = _normalize_for_match(cleaned_kw)
            if norm_kw:
                compiled.append(
                    (cleaned_kw, re.compile(rf"(?<!\w){re.escape(norm_kw)}(?!\w)"))
                )

        self.pain_keywords = tuple(normalized_kws)
        self._pain_patterns: tuple[tuple[str, re.Pattern[str]], ...] = tuple(compiled)
        self.last_run_info: dict[str, Any] = {}

    def classify_video(self, raw: dict[str, Any], keyword: str | None = None) -> dict[str, Any] | None:
        video_id = str(raw.get("video_id") or "").strip()
        if not video_id:
            return None
        author = str(raw.get("author") or "unknown").strip().lstrip("@") or "unknown"
        description = _clean_text(str(raw.get("description") or ""))

        likes = _raw_numeric(raw, "likes", "likes_raw")
        comments = _raw_numeric(raw, "comments_count", "comments_raw")
        views_text = _clean_text(str(raw.get("views_raw") or ""))
        if raw.get("views") is not None and not isinstance(raw.get("views"), bool):
            views = _safe_int(raw.get("views"))
            if views == 0 and views_text:
                views = _safe_int(parse_like_count(views_text))
            elif not views_text and views > 0:
                views_text = _format_compact_count(views)
        else:
            views = _safe_int(parse_like_count(views_text))

        is_viral = likes >= self.viral_threshold or (
            likes == 0 and views > 0 and views >= self.viral_threshold * VIEWS_PER_LIKE_FACTOR
        )
        normalized_desc = _normalize_for_match(description)
        pain_hits = [
            kw for kw, pattern in self._pain_patterns if pattern.search(normalized_desc)
        ]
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
        if _is_page_closed(page):
            raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
        try:
            return bool(page.evaluate(_CAPTCHA_JS))
        except Exception as exc:
            if _is_page_closed(page) or _is_target_closed_error(exc):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
            logger.debug("Lỗi kiểm tra captcha TikTok: %s", exc)
            return False

    @staticmethod
    def _has_videos(page: Page) -> bool:
        if _is_page_closed(page):
            raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
        try:
            return page.query_selector('a[href*="/video/"]') is not None
        except Exception as exc:
            if _is_page_closed(page) or _is_target_closed_error(exc):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
            logger.debug("Lỗi kiểm tra video trên trang TikTok: %s", exc)
            return False

    @staticmethod
    def _needs_user_action(page: Page) -> bool:
        if _is_page_closed(page):
            raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
        try:
            return bool(page.evaluate(_NEEDS_ACTION_JS))
        except Exception as exc:
            if _is_page_closed(page) or _is_target_closed_error(exc):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
            logger.debug("Lỗi kiểm tra login/error wall TikTok: %s", exc)
            return False

    def _wait_for_videos_manual(
        self,
        page: Page,
        on_status: Callable[[str], None] | None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        if _is_page_closed(page):
            raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
        if self._has_videos(page) and not self._needs_user_action(page):
            return
        if on_status:
            try:
                on_status(
                    "TikTok báo lỗi hoặc yêu cầu đăng nhập — hãy bấm Đăng nhập hoặc tải lại trang (F5) "
                    "trong cửa sổ Chrome (chờ tối đa 3 phút)..."
                )
            except Exception as exc:
                logger.debug("Lỗi callback on_status: %s", exc)
        _safe_log("⏸️  Đang chờ người dùng đăng nhập / tải lại trang (F5) tối đa 3 phút...")
        deadline = time.time() + 180
        while time.time() < deadline:
            if _is_page_closed(page):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
            if should_stop is not None and should_stop():
                return
            time.sleep(min(2.0, max(0.0, deadline - time.time())))
            if _is_page_closed(page):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
            if self._has_videos(page) and not self._needs_user_action(page):
                time.sleep(1.5)
                return
        raise TikTokBlockedError(
            "Hết 3 phút chờ nhưng TikTok vẫn chưa hiển thị video. Vui lòng thử lại."
        )

    def _handle_captcha(
        self,
        page: Page,
        headless: bool,
        on_status: Callable[[str], None] | None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        if not self._is_blocked(page):
            return
        if headless:
            raise TikTokBlockedError(CAPTCHA_HEADLESS_MESSAGE)
        if on_status:
            try:
                on_status("TikTok hỏi captcha — hãy kéo/giải tay trong cửa sổ Chrome (chờ tối đa 3 phút)...")
            except Exception as exc:
                logger.debug("Lỗi callback on_status: %s", exc)
        _safe_log("🔐 TikTok yêu cầu giải captcha thủ công (chờ tối đa 3 phút)...")
        deadline = time.time() + 180
        while time.time() < deadline:
            if _is_page_closed(page):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
            if should_stop is not None and should_stop():
                return
            time.sleep(min(2.0, max(0.0, deadline - time.time())))
            if _is_page_closed(page):
                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)
            if not self._is_blocked(page):
                time.sleep(2.0)
                return
        raise TikTokBlockedError(CAPTCHA_TIMEOUT_MESSAGE)

    @staticmethod
    def _upgrade_matched_video(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
        """Nâng cấp bản ghi đã khớp trong `matched` khi có thêm dữ liệu đầy đủ hơn."""
        placeholder_desc = "[Video không có caption]"
        inc_author = str(incoming.get("author") or "").strip()
        if inc_author and inc_author != "unknown" and existing.get("author") in ("", "unknown"):
            existing["author"] = inc_author
            existing["video_url"] = incoming.get("video_url") or existing.get("video_url", "")

        inc_desc = str(incoming.get("description") or "").strip()
        cur_desc = str(existing.get("description") or "").strip()
        if inc_desc and inc_desc != placeholder_desc:
            if not cur_desc or cur_desc == placeholder_desc or len(inc_desc) > len(cur_desc):
                existing["description"] = inc_desc

        existing["likes"] = max(_safe_int(existing.get("likes")), _safe_int(incoming.get("likes")))
        existing["comments_count"] = max(
            _safe_int(existing.get("comments_count")),
            _safe_int(incoming.get("comments_count")),
        )

        inc_views_text = str(incoming.get("views_text") or "").strip()
        cur_views_text = str(existing.get("views_text") or "").strip()
        if inc_views_text:
            inc_views_num = _safe_int(parse_like_count(inc_views_text))
            cur_views_num = _safe_int(parse_like_count(cur_views_text))
            if not cur_views_text or inc_views_num >= cur_views_num:
                existing["views_text"] = inc_views_text

        existing["is_viral"] = bool(existing.get("is_viral")) or bool(incoming.get("is_viral"))
        existing["is_pain_point"] = bool(existing.get("is_pain_point")) or bool(
            incoming.get("is_pain_point")
        )

        merged_kws = list(existing.get("matched_keywords") or [])
        for kw in incoming.get("matched_keywords") or []:
            if kw not in merged_kws:
                merged_kws.append(kw)
        existing["matched_keywords"] = merged_kws

    def hunt(
        self,
        keyword: str | None = None,
        scroll_count: int = 3,
        headless: bool = True,
        on_match: Callable[[dict[str, Any]], None] | None = None,
        on_progress: Callable[[int, int, int], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        deadline_s: float = DEFAULT_DEADLINE_S,
        max_posts: int = MAX_POSTS_DEFAULT,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Chạy đồng bộ (blocking). Gọi qua asyncio.to_thread từ FastAPI."""
        keyword = (keyword or "").strip() or None
        effective_scrolls = max(1, min(int(scroll_count), MAX_SCROLLS))
        effective_max_posts = max(1, int(max_posts))
        effective_deadline = max(1.0, float(deadline_s))
        started = time.monotonic()

        target_url = (
            f"{TIKTOK_URL}/search?q={quote(keyword, safe='')}"
            if keyword
            else f"{TIKTOK_URL}/explore"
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
        matched_by_id: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        seen_discovered: set[str] = set()
        api_items: dict[str, dict[str, Any]] = {}
        raw_cache: dict[str, dict[str, Any]] = {}

        run_info: dict[str, Any] = {
            "status": "ok",
            "warning": None,
            "steps_done": 0,
            "api_count": 0,
            "matched_count": 0,
        }
        self.last_run_info = run_info

        def _notify_status(msg: str) -> None:
            if not on_status:
                return
            try:
                on_status(msg)
            except Exception as cb_exc:
                _safe_log(f"⚠️  Lỗi callback on_status: {cb_exc}")

        def _notify_match(video: dict[str, Any]) -> None:
            if not on_match:
                return
            try:
                on_match(video)
            except Exception as cb_exc:
                _safe_log(f"⚠️  Lỗi callback on_match: {cb_exc}")

        def _notify_progress(step: int, total: int, found: int) -> None:
            if not on_progress:
                return
            try:
                on_progress(step, total, found)
            except Exception as cb_exc:
                _safe_log(f"⚠️  Lỗi callback on_progress: {cb_exc}")

        def _check_should_stop() -> bool:
            if not should_stop:
                return False
            try:
                return bool(should_stop())
            except Exception as cb_exc:
                _safe_log(f"⚠️  Lỗi callback should_stop: {cb_exc}")
                return False

        if not _PROFILE_LOCK.acquire(timeout=_PROFILE_LOCK_TIMEOUT_S):
            msg = (
                "Đang có một lượt quét TikTok khác sử dụng hồ sơ Chrome. "
                "Vui lòng đợi lượt trước hoàn tất rồi thử lại."
            )
            run_info["status"] = "locked"
            run_info["warning"] = msg
            raise TikTokBlockedError(msg)

        context = None
        page: Page | None = None

        def _on_response(response: Any) -> None:
            try:
                if response.status != 200:
                    return
                url = str(getattr(response, "url", "") or "")
                if not any(pat in url for pat in _API_PATTERNS):
                    return
                data = response.json()
                for item in _extract_items_from_api_payload(data):
                    vid = item["video_id"]
                    if vid in api_items:
                        api_items[vid] = _merge_raw_item(api_items[vid], item)
                    else:
                        api_items[vid] = item
            except Exception as exc:
                logger.debug("Bỏ qua response TikTok API không đọc được: %s", exc)

        try:
            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(**launch_kwargs)
                try:
                    context.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                    )
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_default_timeout(30_000)
                    page.on("response", _on_response)

                    _notify_status("Đang mở TikTok...")
                    resp = None
                    goto_attempts = 0
                    while True:
                        goto_attempts += 1
                        try:
                            resp = page.goto(
                                target_url, wait_until="domcontentloaded", timeout=45_000
                            )
                            break
                        except Exception as exc:
                            if _is_page_closed(page) or _is_target_closed_error(exc):
                                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                            is_timeout = "timeout" in str(exc).lower()
                            remaining = effective_deadline - (time.monotonic() - started)
                            if is_timeout and goto_attempts == 1 and remaining > 5.0:
                                _safe_log("⚠️  Tải trang TikTok timeout, đang thử lại 1 lần...")
                                continue
                            if is_timeout:
                                raise TikTokBlockedError(
                                    "Tải trang TikTok bị quá thời gian (timeout). Vui lòng thử lại."
                                ) from exc
                            raise TikTokBlockedError(f"Không thể mở TikTok: {exc}") from exc

                    resp_status = getattr(resp, "status", None) if resp is not None else None
                    if resp_status in (429, 403):
                        raise TikTokBlockedError(
                            f"TikTok trả về HTTP {resp_status} (bị giới hạn hoặc chặn truy cập)."
                        )

                    initial_wait = min(
                        random.randint(2500, 4000),
                        max(100, int((effective_deadline - (time.monotonic() - started)) * 1000)),
                    )
                    page.wait_for_timeout(initial_wait)
                    self._handle_captcha(page, headless, _notify_status, _check_should_stop)

                    if not headless and self._needs_user_action(page):
                        self._wait_for_videos_manual(page, _notify_status, _check_should_stop)
                    elif not self._has_videos(page) and not api_items:
                        try:
                            page.wait_for_selector('a[href*="/video/"]', timeout=15_000)
                        except Exception as exc:
                            if _is_page_closed(page) or _is_target_closed_error(exc):
                                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                            self._handle_captcha(page, headless, _notify_status, _check_should_stop)
                            if not headless and (
                                self._needs_user_action(page)
                                or (not self._has_videos(page) and not api_items)
                            ):
                                self._wait_for_videos_manual(
                                    page, _notify_status, _check_should_stop
                                )
                            elif not self._has_videos(page) and not api_items:
                                if headless and self._needs_user_action(page):
                                    raise TikTokBlockedError(LOGIN_HEADLESS_MESSAGE)
                                _safe_log(
                                    "⚠️  TikTok chưa hiện video — có thể cần đăng nhập/xác minh."
                                )

                    consecutive_no_new = 0

                    for step in range(1, effective_scrolls + 1):
                        if _check_should_stop():
                            run_info["status"] = "stopped"
                            run_info["warning"] = "Đã dừng quét TikTok theo yêu cầu."
                            _safe_log("⏹️  Đã dừng quét TikTok theo yêu cầu.")
                            break

                        if (time.monotonic() - started) > effective_deadline:
                            run_info["status"] = "timeout"
                            run_info["warning"] = f"Đạt giới hạn thời gian {effective_deadline:.0f}s."
                            _safe_log(
                                f"⏱️  {run_info['warning']} Dừng sớm để bảo toàn kết quả."
                            )
                            break

                        if len(matched) >= effective_max_posts:
                            break

                        if _is_page_closed(page):
                            raise TikTokBlockedError(PAGE_CLOSED_MESSAGE)

                        dom_count = 0
                        try:
                            dom_count = int(
                                page.evaluate(
                                    "() => document.querySelectorAll('a[href*=\"/video/\"]').length"
                                )
                            )
                        except Exception as exc:
                            if _is_page_closed(page) or _is_target_closed_error(exc):
                                raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                            logger.debug("Lỗi đếm video DOM TikTok: %s", exc)

                        merged: dict[str, dict[str, Any]] = {
                            vid: dict(item) for vid, item in api_items.items()
                        }
                        dom_videos: list[dict[str, Any]] = []
                        if len(api_items) < dom_count or not api_items:
                            try:
                                raw_dom = page.evaluate(_EXTRACT_VIDEOS_JS)
                                dom_videos = raw_dom if isinstance(raw_dom, list) else []
                            except Exception as exc:
                                if _is_page_closed(page) or _is_target_closed_error(exc):
                                    raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                                logger.debug("Lỗi trích xuất DOM TikTok: %s", exc)
                                dom_videos = []
                            for dv in dom_videos:
                                if not isinstance(dv, dict):
                                    continue
                                vid = str(dv.get("video_id") or "").strip()
                                if not vid:
                                    continue
                                if vid in merged:
                                    merged[vid] = _merge_raw_item(merged[vid], dv)
                                else:
                                    merged[vid] = dv

                        new_discovered = 0
                        for vid, item in list(merged.items()):
                            if vid in raw_cache:
                                merged[vid] = _merge_raw_item(raw_cache[vid], item)
                            raw_cache[vid] = merged[vid]
                            if vid not in seen_discovered:
                                seen_discovered.add(vid)
                                new_discovered += 1

                        if new_discovered == 0:
                            consecutive_no_new += 1
                        else:
                            consecutive_no_new = 0

                        for raw in merged.values():
                            video = self.classify_video(raw, keyword)
                            if not video:
                                continue
                            vid = video["video_id"]
                            if vid in matched_by_id:
                                self._upgrade_matched_video(matched_by_id[vid], video)
                                continue
                            if vid in seen or len(matched) >= effective_max_posts:
                                continue
                            seen.add(vid)
                            matched.append(video)
                            matched_by_id[vid] = video
                            _notify_match(video)

                        run_info["steps_done"] = step
                        _notify_progress(step, effective_scrolls, len(matched))
                        _safe_log(
                            f"📜 TikTok cuộn {step}/{effective_scrolls} | API: {len(api_items)} | "
                            f"DOM: {len(dom_videos)} | Trúng: {len(matched)}"
                        )

                        if len(matched) >= effective_max_posts:
                            _safe_log(
                                f"🎯 Đã đạt giới hạn {effective_max_posts} video, dừng quét."
                            )
                            break

                        if consecutive_no_new >= 2 and step < effective_scrolls:
                            run_info["warning"] = (
                                "Không có video mới trong 2 nhịp liên tiếp, dừng sớm để tiết kiệm thời gian."
                            )
                            _safe_log(f"🛑 {run_info['warning']}")
                            break

                        if step < effective_scrolls:
                            if _check_should_stop():
                                run_info["status"] = "stopped"
                                run_info["warning"] = "Đã dừng quét TikTok theo yêu cầu."
                                break

                            remaining = effective_deadline - (time.monotonic() - started)
                            if remaining <= 0:
                                run_info["status"] = "timeout"
                                run_info["warning"] = (
                                    f"Đạt giới hạn thời gian {effective_deadline:.0f}s."
                                )
                                _safe_log(
                                    f"⏱️  {run_info['warning']} Dừng sớm để bảo toàn kết quả."
                                )
                                break

                            try:
                                page.evaluate(
                                    "y => window.scrollBy({ top: y, behavior: 'smooth' })",
                                    random.randint(800, 1400),
                                )
                            except Exception as exc:
                                if _is_page_closed(page) or _is_target_closed_error(exc):
                                    raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                                raise

                            wait_ms = min(
                                random.randint(2000, 4000),
                                max(50, int(remaining * 1000)),
                            )
                            try:
                                page.wait_for_timeout(wait_ms)
                            except Exception as exc:
                                if _is_page_closed(page) or _is_target_closed_error(exc):
                                    raise TikTokBlockedError(PAGE_CLOSED_MESSAGE) from exc
                                raise

                            self._handle_captcha(
                                page, headless, _notify_status, _check_should_stop
                            )
                            if not headless and self._needs_user_action(page):
                                self._wait_for_videos_manual(
                                    page, _notify_status, _check_should_stop
                                )
                finally:
                    if page is not None:
                        remove_listener = getattr(page, "remove_listener", None)
                        if callable(remove_listener):
                            try:
                                remove_listener("response", _on_response)
                            except Exception:
                                pass
                    if context is not None:
                        try:
                            context.close()
                        except Exception as close_exc:
                            logger.debug("Lỗi đóng context TikTok: %s", close_exc)
        except TikTokBlockedError as exc:
            if matched:
                run_info["status"] = "partial_blocked"
                run_info["warning"] = str(exc)
                _notify_status(
                    f"{exc} (đã bảo toàn {len(matched)} video)"
                )
                _safe_log(f"⚠️  {exc} (đã bảo toàn {len(matched)} video)")
                return matched
            run_info["status"] = "blocked"
            run_info["warning"] = str(exc)
            raise
        except Exception as exc:
            if matched:
                run_info["status"] = "partial_error"
                run_info["warning"] = f"Lỗi khi quét TikTok: {exc}"
                _notify_status(
                    f"Lỗi giữa chừng: {exc} (đã bảo toàn {len(matched)} video)"
                )
                _safe_log(f"⚠️  {run_info['warning']} (đã bảo toàn {len(matched)} video)")
                return matched
            run_info["status"] = "error"
            run_info["warning"] = f"Lỗi khi quét TikTok: {exc}"
            raise
        finally:
            run_info["api_count"] = len(api_items)
            run_info["matched_count"] = len(matched)
            self.last_run_info = run_info
            _PROFILE_LOCK.release()

        return matched
