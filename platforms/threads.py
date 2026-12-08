import hashlib
import random
import re
import time
import unicodedata
from typing import Any, Callable
from urllib.parse import quote

from playwright.sync_api import Page

THREADS_URL = "https://www.threads.com"
VIRAL_LIKES_THRESHOLD = 100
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

_EXTRACT_POSTS_JS = """
() => {
  const UI_NOISE = new Set([
    'follow', 'following', 'theo dõi', 'đang theo dõi',
    'translate', 'dịch', 'see translation', 'xem bản dịch',
    'verified', 'đã xác minh', 'like', 'thích', 'reply',
    'trả lời', 'repost', 'đăng lại', 'share', 'chia sẻ',
    'author', 'tác giả', 'pinned', 'đã ghim', 'cuộc trò chuyện đầu tiên'
  ]);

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
  for (const box of containers) {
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

    if (!author) {
      const profileLink = box.querySelector('a[href^="/@"]');
      const href = profileLink?.getAttribute('href') || '';
      const match = href.match(/\\/@([^/?#]+)/);
      if (match) author = match[1];
    }

    let likesRaw = '0';
    const LIKE_LABELS = new Set(['thích', 'like', 'bỏ thích', 'unlike']);
    let likeSvg = null;
    for (const svg of box.querySelectorAll('svg')) {
      const label = (
        svg.getAttribute('aria-label') ||
        svg.querySelector('title')?.textContent ||
        ''
      ).trim().toLowerCase();
      if (LIKE_LABELS.has(label)) {
        likeSvg = svg;
        break;
      }
    }

    let likeBtn = likeSvg
      ? (likeSvg.closest('[role="button"], button') || likeSvg.parentElement)
      : null;

    if (!likeBtn) {
      const actionBarBtn = Array.from(box.querySelectorAll('[role="button"], button')).find(
        b => b.querySelector('svg') && (b.parentElement?.parentElement?.children?.length || 0) >= 4
      );
      if (actionBarBtn) likeBtn = actionBarBtn;
    }

    if (likeBtn) {
      const candidates = [
        likeBtn.innerText,
        likeBtn.textContent,
        likeBtn.nextElementSibling?.innerText,
        likeBtn.nextElementSibling?.textContent,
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

      if (!lines.includes(text)) {
        lines.push(text);
      }
    }

    const content = lines.join('\\n').trim();
    if (!content && !url && likesRaw === '0') continue;

    posts.push({
      post_id: postId,
      author,
      content,
      url,
      likes_raw: likesRaw,
    });
  }
  return posts;
}
"""


_CAROUSEL_LINE_RE = re.compile(r"^\s*\d{1,2}\s*/\s*\d{1,2}\s*$", re.MULTILINE)
_CAROUSEL_TAIL_RE = re.compile(r"(?:\s+\d{1,2}\s*/\s*\d{1,2})\s*$")
_EDGE_NOISE_LINE_RE = re.compile(
    r"^\s*(?:cuộc trò chuyện đầu tiên|translate|dịch)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_LEADING_NOISE_RE = re.compile(
    r"^\s*(?:cuộc trò chuyện đầu tiên|translate|dịch)(?:\s+|$)",
    re.IGNORECASE,
)
_TRAILING_NOISE_RE = re.compile(
    r"(?:^|\s+)(?:cuộc trò chuyện đầu tiên|translate|dịch)\s*$",
    re.IGNORECASE,
)


_TRAILING_JUNK_LINE_RE = re.compile(
    r"^(?:\d{1,3}(?:\s*/\s*\d{1,3})?|cuộc trò chuyện đầu tiên|translate|dịch)$",
    re.IGNORECASE,
)


_BOX_JUNK_RE = re.compile("[\uFFFC\uFFFD\u25A1\uE000-\uF8FF\uFE0F\u200D]+")


def clean_post_content(text: str) -> str:
    """Clean Threads carousel counters and UI noise while preserving all emojis."""
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text)
    text = _BOX_JUNK_RE.sub("", text)
    cleaned = _EDGE_NOISE_LINE_RE.sub("", text)
    cleaned = _CAROUSEL_LINE_RE.sub("", cleaned)
    cleaned = _LEADING_NOISE_RE.sub("", cleaned)
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned)
    cleaned = _CAROUSEL_TAIL_RE.sub("", cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    while lines and _TRAILING_JUNK_LINE_RE.match(lines[-1]):
        lines.pop()
    return "\n".join(lines).strip()


def parse_like_count(raw: str) -> int:
    """Parse like counts across EN/VI formats (e.g., '512', '1,234', '1.2K', '2,5 N')."""
    if not raw:
        return 0
    match = _COUNT_RE.search(raw.strip())
    if not match:
        return 0
    num_str, unit = match.group(1), match.group(2)
    if unit:
        multiplier = _MULTIPLIERS.get(unit.lower(), 1)
        try:
            return int(round(float(num_str.replace(",", ".")) * multiplier))
        except ValueError:
            return 0
    digits_only = num_str.replace(".", "").replace(",", "")
    return int(digits_only) if digits_only.isdigit() else 0


class ThreadsHunter:
    """Modular hunter for Threads (threads.com): viral posts & pain-point discovery."""

    platform_name = "threads"

    def __init__(
        self,
        viral_threshold: int = VIRAL_LIKES_THRESHOLD,
        pain_keywords: tuple[str, ...] = PAIN_KEYWORDS,
    ) -> None:
        self.viral_threshold = viral_threshold
        self.pain_keywords = tuple(kw.lower() for kw in pain_keywords)

    def classify_post(
        self, raw_post: dict[str, Any], search_keyword: str | None = None
    ) -> dict[str, Any] | None:
        content = clean_post_content(raw_post.get("content") or "")
        author = (raw_post.get("author") or "unknown").strip()
        likes = parse_like_count(str(raw_post.get("likes_raw") or "0"))
        content_lower = content.lower()

        is_viral = likes >= self.viral_threshold
        matched_keywords = [kw for kw in self.pain_keywords if kw in content_lower]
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
        else:
            category = "💡 NỖI ĐAU"

        post_id = (raw_post.get("post_id") or "").strip()
        if not post_id:
            digest = hashlib.sha256(f"{author}:{content[:140]}".encode("utf-8")).hexdigest()
            post_id = digest[:16]

        return {
            "platform": self.platform_name,
            "post_id": post_id,
            "author": author,
            "content": content,
            "url": (raw_post.get("url") or "").strip(),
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
    ) -> list[dict[str, Any]]:
        keyword = (keyword or "").strip() or None
        if keyword:
            target_url = f"{THREADS_URL}/search?q={quote(keyword)}&serp_type=default"
            print(f"🔍 Chế độ tìm kiếm từ khóa: {keyword}")
        else:
            target_url = THREADS_URL
        print(f"🌐 Đang mở {target_url} ...")
        page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)

        try:
            page.wait_for_selector(
                'div[data-pressable-container="true"], a[href*="/post/"]',
                timeout=15_000,
            )
        except Exception:
            print("⚠️  Không thấy feed tải ngay — hãy kiểm tra xem bạn đã đăng nhập Threads chưa.")

        time.sleep(random.uniform(2.0, 3.0))

        matched_posts: list[dict[str, Any]] = []
        seen_session: set[str] = set()

        for step in range(1, scrolls + 1):
            raw_posts = page.evaluate(_EXTRACT_POSTS_JS)
            if step == 1:
                for sample in raw_posts[:3]:
                    likes = parse_like_count(str(sample.get("likes_raw") or "0"))
                    text = (sample.get("content") or "").replace("\n", " ").strip()
                    print(f"[DEBUG] tim={likes} | text={text[:50]}")

            step_hits = 0

            for raw in raw_posts:
                post = self.classify_post(raw, search_keyword=keyword)
                if not post:
                    continue
                if post["post_id"] in seen_session:
                    continue
                seen_session.add(post["post_id"])
                matched_posts.append(post)
                step_hits += 1
                if on_match:
                    on_match(post)

            if on_progress:
                on_progress(step, scrolls, len(matched_posts))

            print(
                f"📜 Cuộn {step}/{scrolls} | Đọc {len(raw_posts)} bài hiển thị | "
                f"Trúng mới trong nhịp này: {step_hits}"
            )

            if step < scrolls:
                distance = random.randint(750, 1250)
                page.evaluate("y => window.scrollBy({ top: y, behavior: 'smooth' })", distance)
                delay = random.uniform(2.0, 4.0)
                time.sleep(delay)

        return matched_posts
