from collections.abc import Iterable
import hashlib
import logging
import math
import random
import re
import sys
import time
import unicodedata
from typing import Any, Callable
from urllib.parse import quote

from playwright.sync_api import Page

logger = logging.getLogger(__name__)

THREADS_URL = "https://www.threads.com"
VIRAL_LIKES_THRESHOLD = 100
MAX_SCROLLS = 50
DEFAULT_DEADLINE_S = 180.0
MAX_POSTS_DEFAULT = 200
MAX_CONTENT_LENGTH = 5000
MAX_LIKE_COUNT = 10_000_000_000

PAIN_KEYWORDS = (
    "có web nào",
    "web nào",
    "app nào",
    "tool nào",
    "phần mềm nào",
    "làm sao để",
    "cách tải",
    "cách làm",
    "ai biết",
    "xin link",
    "tìm giúp",
    "chỉ giúp",
    "có cách nào",
    "tự động hóa",
    "nên dùng cái nào",
    "trang web nào",
    "tìm tool",
    "xin tool",
    "xin web",
    "công cụ nào",
)

_COUNT_RE = re.compile(
    r"(\d+(?:[.,]\d+)*)\s*(triệu|nghìn|ngàn|tỷ|tỉ|tr|k|m|b|n)?(?![a-zà-ỹ])",
    re.IGNORECASE,
)

_MULTIPLIERS = {
    "k": 1_000,
    "n": 1_000,
    "nghìn": 1_000,
    "ngàn": 1_000,
    "m": 1_000_000,
    "tr": 1_000_000,
    "triệu": 1_000_000,
    "b": 1_000_000_000,
    "tỷ": 1_000_000_000,
    "tỉ": 1_000_000_000,
}

_BLOCKED_URL_MARKERS = ("/login", "challenge", "checkpoint")


def _safe_log(msg: str) -> None:
    """Print log lines safely on Windows consoles (including cp1252) without raising."""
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
        logger.info(ascii_msg)


_EXTRACT_POSTS_JS = """
() => {
  const UI_NOISE = new Set([
    'follow', 'following', 'theo dõi', 'đang theo dõi',
    'translate', 'dịch', 'see translation', 'xem bản dịch',
    'verified', 'đã xác minh', 'like', 'thích', 'reply',
    'trả lời', 'repost', 'đăng lại', 'share', 'chia sẻ',
    'author', 'tác giả', 'pinned', 'đã ghim', 'cuộc trò chuyện đầu tiên'
  ]);

  const LIKE_EXACT = new Set(['thích', 'like', 'bỏ thích', 'unlike']);
  const LIKE_PREFIXES = ['thích ', 'like ', 'bỏ thích ', 'unlike '];
  const isLikeLabel = (raw) => {
    const label = (raw || '').trim().toLowerCase();
    if (!label) return false;
    if (LIKE_EXACT.has(label)) return true;
    return LIKE_PREFIXES.some(prefix => label.startsWith(prefix));
  };

  let containers = Array.from(
    document.querySelectorAll('div[data-pressable-container="true"]')
  );

  if (containers.length === 0) {
    const seen = new Set();
    for (const link of document.querySelectorAll('a[href*="/post/"]')) {
      const box = link.closest('article') || link.parentElement?.parentElement?.parentElement?.parentElement;
      if (box && !seen.has(box)) {
        seen.add(box);
        containers.push(box);
      }
    }
  }

  const posts = [];
  for (let idx = 0; idx < containers.length; idx++) {
    const box = containers[idx];
    const postLink = box.querySelector('a[href*="/post/"]');
    let author = '';
    let postId = '';
    let url = '';

    if (postLink) {
      const href = postLink.getAttribute('href') || '';
      const match = href.match(/\\/@([^/]+)\\/post\\/([^/?#]+)/);
      if (match) {
        author = match[1];
        postId = match[2];
        url = `https://www.threads.com/@${author}/post/${postId}`;
      }
    }

    if (!postId || !url) continue;

    if (!author) {
      const profileLink = box.querySelector('a[href^="/@"]');
      const href = profileLink?.getAttribute('href') || '';
      const match = href.match(/\\/@([^/?#]+)/);
      if (match) author = match[1];
    }

    let likesRaw = '0';
    let likeBtn = null;

    for (const btn of box.querySelectorAll('[role="button"], button')) {
      if (isLikeLabel(btn.getAttribute('aria-label'))) {
        likeBtn = btn;
        break;
      }
      for (const svg of btn.querySelectorAll('svg')) {
        if (
          isLikeLabel(svg.getAttribute('aria-label')) ||
          isLikeLabel(svg.querySelector('title')?.textContent)
        ) {
          likeBtn = btn;
          break;
        }
      }
      if (likeBtn) break;
    }

    if (!likeBtn) {
      for (const svg of box.querySelectorAll('svg')) {
        if (
          isLikeLabel(svg.getAttribute('aria-label')) ||
          isLikeLabel(svg.querySelector('title')?.textContent)
        ) {
          likeBtn = svg.closest('[role="button"], button') || svg.parentElement;
          break;
        }
      }
    }

    if (likeBtn) {
      const candidates = [
        likeBtn.innerText,
        likeBtn.textContent,
        likeBtn.nextElementSibling?.innerText,
        likeBtn.nextElementSibling?.textContent,
        likeBtn.getAttribute('aria-label'),
      ];
      for (const raw of candidates) {
        const cleaned = (raw || '').trim();
        if (cleaned && /\\d/.test(cleaned)) {
          likesRaw = cleaned;
          break;
        }
      }
    }

    const lines = [];
    const textNodes = box.querySelectorAll('span[dir="auto"], div[dir="auto"]');
    for (const el of textNodes) {
      if (el.closest('button, [role="button"], time')) continue;
      const parentAnchor = el.closest('a');
      if (parentAnchor && !(parentAnchor.getAttribute('href') || '').includes('/post/')) {
        continue;
      }
      if (el.querySelector('span[dir="auto"], div[dir="auto"]')) continue;

      const text = (el.innerText || '').trim();
      if (!text) continue;

      const lower = text.toLowerCase();
      if (lower === author.toLowerCase() || UI_NOISE.has(lower)) continue;
      if (/^\\d+[smhdw]$|^\\d+\\s*(giờ|phút|ngày|tuần|giây)$/i.test(text)) continue;
      if (/^[\\d.,]+\\s*(k|m|n|tr)?$/i.test(text)) continue;
      if (lines.length === 0 && /^\\d{1,2}\\/\\d{1,2}\\/\\d{2,4}$/.test(text)) continue;

      if (!lines.includes(text)) {
        lines.push(text);
      }
    }

    const content = lines.join('\\n').trim();
    if (!content && !url && likesRaw === '0') continue;

    posts.push({
      post_id: postId,
      post_index: idx,
      author,
      content,
      url,
      likes_raw: likesRaw,
    });
  }
  return posts;
}
"""


_CAROUSEL_LINE_RE = re.compile(r"^\s*\d{1,2}\s*/\s*\d{1,2}\s*$")
_VERTICAL_CAROUSEL_RE = re.compile(
    r"^\s*\d{1,2}\s*\r?\n\s*/\s*\r?\n\s*\d{1,2}\s*$",
    re.MULTILINE,
)
_CAROUSEL_NUM_RE = re.compile(r"^\d{1,2}$")
_LEADING_DATE_LINE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_UI_NOISE_LINE_RE = re.compile(
    r"^\s*(?:cuộc trò chuyện đầu tiên|translate|dịch|see translation|xem bản dịch)\s*$",
    re.IGNORECASE,
)
_BOX_JUNK_RE = re.compile("[\uFFFC\uFFFD\u25A1\uE000-\uF8FF]+")


def clean_post_content(text: str) -> str:
    """Clean standalone Threads UI noise, dates, and carousel counters while preserving emojis."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text)
    text = _BOX_JUNK_RE.sub("", text)
    text = _VERTICAL_CAROUSEL_RE.sub("", text)
    raw_cleaned: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _UI_NOISE_LINE_RE.match(line) or _CAROUSEL_LINE_RE.match(line):
            continue
        raw_cleaned.append(line)

    cleaned_lines: list[str] = []
    i = 0
    while i < len(raw_cleaned):
        if (
            i + 2 < len(raw_cleaned)
            and _CAROUSEL_NUM_RE.match(raw_cleaned[i])
            and raw_cleaned[i + 1] == "/"
            and _CAROUSEL_NUM_RE.match(raw_cleaned[i + 2])
        ):
            i += 3
            continue
        cleaned_lines.append(raw_cleaned[i])
        i += 1

    while (
        len(cleaned_lines) >= 3
        and _CAROUSEL_NUM_RE.match(cleaned_lines[-3])
        and cleaned_lines[-2] == "/"
        and _CAROUSEL_NUM_RE.match(cleaned_lines[-1])
    ):
        del cleaned_lines[-3:]

    while cleaned_lines and _LEADING_DATE_LINE_RE.match(cleaned_lines[0]):
        cleaned_lines.pop(0)

    result = "\n".join(cleaned_lines).strip()
    if len(result) > MAX_CONTENT_LENGTH:
        result = result[:MAX_CONTENT_LENGTH]
    return result


def _parse_scaled_number(num_str: str) -> float:
    """Parse number with thousands vs decimal separator disambiguation."""
    if "." not in num_str and "," not in num_str:
        return float(num_str)

    last_sep = max(num_str.rfind("."), num_str.rfind(","))
    int_part = num_str[:last_sep]
    frac_part = num_str[last_sep + 1 :]
    groups = re.split(r"[.,]", num_str)

    if len(frac_part) == 3 and len(groups) >= 2 and all(len(g) == 3 for g in groups[1:]):
        return float(num_str.replace(".", "").replace(",", ""))

    if len(frac_part) in (1, 2):
        clean_int = int_part.replace(".", "").replace(",", "") or "0"
        return float(f"{clean_int}.{frac_part}")

    return float(num_str.replace(",", "."))


def parse_like_count(raw: str) -> int:
    """Parse like counts across EN/VI formats (e.g., '512', '1,234', '1.2K', '2,5 N', '1,234 K')."""
    if not raw:
        return 0
    match = _COUNT_RE.search(str(raw).strip())
    if not match:
        return 0
    num_str, unit = match.group(1), match.group(2)
    try:
        if unit:
            multiplier = _MULTIPLIERS.get(unit.lower(), 1)
            val = _parse_scaled_number(num_str)
            scaled = val * multiplier
            if not math.isfinite(scaled) or scaled < 0 or scaled > MAX_LIKE_COUNT:
                return 0
            return int(round(scaled))

        digits_only = num_str.replace(".", "").replace(",", "")
        if not digits_only.isdigit() or len(digits_only) > 15:
            return 0
        value = int(digits_only)
        return value if 0 <= value <= MAX_LIKE_COUNT else 0
    except (ValueError, OverflowError):
        return 0


def _normalize_for_match(text: str) -> str:
    """Normalize text for accent-insensitive, word-boundary Vietnamese keyword matching."""
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    lowered = stripped.lower().replace("đ", "d")
    return re.sub(r"\s+", " ", lowered).strip()


def _is_blocked_url(url: str | None) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _BLOCKED_URL_MARKERS)


class ThreadsHunter:
    """Modular hunter for Threads (threads.com): viral posts & pain-point discovery."""

    platform_name = "threads"

    def __init__(
        self,
        viral_threshold: int = VIRAL_LIKES_THRESHOLD,
        pain_keywords: tuple[str, ...] | Iterable[str] = PAIN_KEYWORDS,
    ) -> None:
        self.viral_threshold = max(1, int(viral_threshold))
        if isinstance(pain_keywords, str):
            raw_keywords: Iterable[str] = (pain_keywords,)
        else:
            raw_keywords = pain_keywords
        self.pain_keywords = tuple(
            str(kw).strip().lower() for kw in raw_keywords if str(kw).strip()
        )
        compiled: list[tuple[str, re.Pattern[str]]] = []
        for kw in self.pain_keywords:
            norm_kw = _normalize_for_match(kw)
            if norm_kw:
                compiled.append((kw, re.compile(rf"(?<!\w){re.escape(norm_kw)}(?!\w)")))
        self._pain_patterns: tuple[tuple[str, re.Pattern[str]], ...] = tuple(compiled)
        self.last_run_info: dict[str, Any] = {}

    def classify_post(
        self, raw_post: dict[str, Any], search_keyword: str | None = None
    ) -> dict[str, Any] | None:
        content = clean_post_content(raw_post.get("content") or "")
        author = (raw_post.get("author") or "unknown").strip() or "unknown"
        likes_raw = str(raw_post.get("likes_raw") or "0")
        likes = parse_like_count(likes_raw)
        url = (raw_post.get("url") or "").strip()

        normalized_content = _normalize_for_match(content)
        is_viral = likes >= self.viral_threshold
        matched_keywords = [
            kw for kw, pattern in self._pain_patterns if pattern.search(normalized_content)
        ]
        is_pain = bool(matched_keywords)

        if search_keyword:
            matched_keywords = matched_keywords + [f"Tìm kiếm: {search_keyword}"]
            if not is_viral and not content:
                return None
        elif not is_viral and not is_pain:
            return None

        if not content:
            content = "[Bài đăng ảnh/video]"

        if is_viral and is_pain:
            category = "🔥 VIRAL + 💡 NỖI ĐAU"
        elif is_viral:
            category = "🔥 VIRAL"
        elif is_pain:
            category = "💡 NỖI ĐAU"
        else:
            category = "🔎 TÌM KIẾM"

        post_id = (raw_post.get("post_id") or "").strip()
        if not post_id:
            post_index = raw_post.get("post_index", raw_post.get("index", ""))
            fingerprint = (
                f"{author}|{url}|{likes}|{likes_raw.strip()}|{post_index}|{content[:140]}"
            )
            digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
            post_id = digest[:16]

        return {
            "platform": self.platform_name,
            "post_id": post_id,
            "author": author,
            "content": content,
            "url": url,
            "likes": likes,
            "category": category,
            "matched_keywords": matched_keywords,
        }

    def hunt(
        self,
        page: Page,
        scrolls: int = 10,
        on_match: Callable[[dict[str, Any]], None] | None = None,
        on_progress: Callable[[int, int, int], None] | None = None,
        keyword: str | None = None,
        deadline_s: float = DEFAULT_DEADLINE_S,
        max_posts: int = MAX_POSTS_DEFAULT,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        keyword = (keyword or "").strip() or None
        effective_scrolls = max(1, min(int(scrolls), MAX_SCROLLS))
        effective_max_posts = max(1, int(max_posts))
        started = time.monotonic()

        matched_posts: list[dict[str, Any]] = []
        seen_session: set[str] = set()
        seen_raw_keys: set[tuple[Any, ...]] = set()
        nonzero_likes_count = 0

        run_info: dict[str, Any] = {
            "status": "ok",
            "warning": None,
            "steps_done": 0,
            "likes_zero_warning": False,
        }
        self.last_run_info = run_info

        def _check_should_stop() -> bool:
            if not should_stop:
                return False
            try:
                return bool(should_stop())
            except Exception as exc:
                _safe_log(f"⚠️  Lỗi callback should_stop: {exc}")
                return False

        if keyword:
            target_url = f"{THREADS_URL}/search?q={quote(keyword, safe='')}&serp_type=default"
            _safe_log(f"🔍 Chế độ tìm kiếm từ khóa: {keyword}")
        else:
            target_url = THREADS_URL
        _safe_log(f"🌐 Đang mở {target_url} ...")

        try:
            resp = page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
            resp_status = getattr(resp, "status", None) if resp is not None else None
            if resp_status in (429, 403):
                run_info["status"] = "blocked"
                run_info["warning"] = (
                    f"Threads trả về HTTP {resp_status} (bị giới hạn hoặc chặn truy cập)."
                )
                _safe_log(f"🛑 {run_info['warning']}")
                return matched_posts

            if _is_blocked_url(getattr(page, "url", "")):
                run_info["status"] = "blocked"
                run_info["warning"] = (
                    "Threads yêu cầu đăng nhập hoặc xác minh (login/challenge/checkpoint)."
                )
                _safe_log(f"🛑 {run_info['warning']}")
                return matched_posts

            try:
                page.wait_for_selector(
                    'div[data-pressable-container="true"], a[href*="/post/"]',
                    timeout=15_000,
                )
            except Exception:
                _safe_log("⚠️  Không thấy feed tải ngay — hãy kiểm tra xem bạn đã đăng nhập Threads chưa.")

            if _is_blocked_url(getattr(page, "url", "")):
                run_info["status"] = "blocked"
                run_info["warning"] = (
                    "Threads chuyển hướng sang trang đăng nhập hoặc xác minh — hãy đăng nhập lại."
                )
                _safe_log(f"🛑 {run_info['warning']}")
                return matched_posts

            if _check_should_stop():
                run_info["status"] = "stopped"
                run_info["warning"] = "Đã dừng theo yêu cầu trước khi bắt đầu quét."
                return matched_posts

            remaining = deadline_s - (time.monotonic() - started)
            if remaining <= 0:
                run_info["status"] = "timeout"
                run_info["warning"] = "Hết thời gian chờ tải trang ban đầu."
                return matched_posts
            time.sleep(min(random.uniform(2.0, 3.0), remaining))

            consecutive_empty = 0
            consecutive_no_scroll = 0

            for step in range(1, effective_scrolls + 1):
                if _check_should_stop():
                    run_info["status"] = "stopped"
                    run_info["warning"] = "Đã dừng quét theo yêu cầu."
                    _safe_log("⏹️  Đã dừng quét Threads theo yêu cầu.")
                    break

                if (time.monotonic() - started) > deadline_s:
                    run_info["status"] = "timeout"
                    run_info["warning"] = f"Đạt giới hạn thời gian {deadline_s:.0f}s."
                    _safe_log(f"⏱️  {run_info['warning']} Dừng sớm để bảo toàn kết quả.")
                    break

                if len(matched_posts) >= effective_max_posts:
                    break

                raw_result = page.evaluate(_EXTRACT_POSTS_JS)
                raw_posts = raw_result if isinstance(raw_result, list) else []
                run_info["steps_done"] = step

                if len(raw_posts) == 0:
                    consecutive_empty += 1
                else:
                    consecutive_empty = 0

                new_raw_in_step = 0
                step_hits = 0

                for raw in raw_posts:
                    if not isinstance(raw, dict):
                        continue
                    raw_key = (
                        raw.get("post_id") or "",
                        raw.get("url") or "",
                        raw.get("author") or "",
                        raw.get("post_index", raw.get("index", "")),
                        (raw.get("content") or "")[:60],
                    )
                    if raw_key not in seen_raw_keys:
                        seen_raw_keys.add(raw_key)
                        new_raw_in_step += 1
                        if parse_like_count(str(raw.get("likes_raw") or "0")) > 0:
                            nonzero_likes_count += 1

                    post = self.classify_post(raw, search_keyword=keyword)
                    if not post:
                        continue
                    if post["post_id"] in seen_session:
                        continue
                    seen_session.add(post["post_id"])
                    matched_posts.append(post)
                    step_hits += 1
                    if on_match:
                        try:
                            on_match(post)
                        except Exception as cb_exc:
                            _safe_log(f"⚠️  Lỗi callback on_match: {cb_exc}")
                    if len(matched_posts) >= effective_max_posts:
                        break

                if on_progress:
                    try:
                        on_progress(step, effective_scrolls, len(matched_posts))
                    except Exception as cb_exc:
                        _safe_log(f"⚠️  Lỗi callback on_progress: {cb_exc}")

                _safe_log(
                    f"📜 Cuộn {step}/{effective_scrolls} | Đọc {len(raw_posts)} bài hiển thị | "
                    f"Trúng mới trong nhịp này: {step_hits}"
                )

                if consecutive_empty >= 3:
                    run_info["status"] = "dom_changed"
                    run_info["warning"] = (
                        "Không đọc được bài viết trong 3 nhịp liên tiếp — DOM Threads có thể đã đổi hoặc hết feed."
                    )
                    _safe_log(f"⚠️  {run_info['warning']}")
                    break

                if len(matched_posts) >= effective_max_posts:
                    _safe_log(f"🎯 Đã đạt giới hạn {effective_max_posts} bài, dừng quét.")
                    break

                if step < effective_scrolls:
                    if _check_should_stop():
                        run_info["status"] = "stopped"
                        run_info["warning"] = "Đã dừng quét theo yêu cầu."
                        break

                    remaining = deadline_s - (time.monotonic() - started)
                    if remaining <= 0:
                        run_info["status"] = "timeout"
                        run_info["warning"] = f"Đạt giới hạn thời gian {deadline_s:.0f}s."
                        _safe_log(f"⏱️  {run_info['warning']} Dừng sớm để bảo toàn kết quả.")
                        break

                    before_y = page.evaluate("() => window.scrollY || 0")
                    page.evaluate(
                        "() => {"
                        " const dist = Math.round((window.innerHeight || 720) * (0.60 + Math.random() * 0.12));"
                        " window.scrollBy({ top: dist, behavior: 'smooth' });"
                        " return dist;"
                        "}"
                    )

                    remaining = deadline_s - (time.monotonic() - started)
                    if remaining <= 0:
                        run_info["status"] = "timeout"
                        run_info["warning"] = f"Đạt giới hạn thời gian {deadline_s:.0f}s."
                        _safe_log(f"⏱️  {run_info['warning']} Dừng sớm để bảo toàn kết quả.")
                        break
                    time.sleep(min(random.uniform(2.0, 4.0), remaining))

                    after_y = page.evaluate("() => window.scrollY || 0")
                    if (
                        isinstance(before_y, (int, float))
                        and isinstance(after_y, (int, float))
                        and after_y <= before_y
                        and new_raw_in_step == 0
                    ):
                        consecutive_no_scroll += 1
                        if consecutive_no_scroll >= 2:
                            _safe_log("🛑 Đã chạm đáy feed Threads (scrollY không tăng).")
                            break
                    else:
                        consecutive_no_scroll = 0
        except Exception as exc:
            run_info["status"] = "error"
            run_info["warning"] = f"Lỗi khi quét Threads: {exc}"
            _safe_log(f"⚠️  {run_info['warning']} (đã bảo toàn {len(matched_posts)} bài)")
        finally:
            if len(seen_raw_keys) >= 5 and nonzero_likes_count == 0:
                run_info["likes_zero_warning"] = True
                zero_msg = (
                    "Cảnh báo: Đọc được từ 5 bài trở lên nhưng tất cả đều có 0 tim — selector nút Like có thể đã thay đổi."
                )
                _safe_log(f"⚠️  {zero_msg}")
                if not run_info["warning"]:
                    run_info["warning"] = zero_msg
            self.last_run_info = run_info

        return matched_posts
