import base64
import io
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent.parent
AUDITS_DIR = BASE_DIR / "static" / "audits"
_AUDIT_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def clear_audit_files() -> int:
    """Xóa các file ảnh media (.png, .jpg, .jpeg, .webp) trong static/audits/, giữ nguyên thư mục gốc và .gitkeep."""
    removed = 0
    if not AUDITS_DIR.exists():
        return 0
    for item in AUDITS_DIR.iterdir():
        if item.name == ".gitkeep" or not item.is_file():
            continue
        if item.suffix.lower() not in _AUDIT_MEDIA_EXTS:
            continue
        try:
            item.unlink()
            removed += 1
        except PermissionError:
            pass
        except OSError:
            pass
    return removed

_DOM_INSPECT_JS = """
() => {
  const brokenImages = Array.from(document.images || [])
    .filter(img => img.complete && img.naturalWidth === 0)
    .map(img => img.currentSrc || img.src || img.getAttribute('src') || '(không có src)');

  const title = (document.title || '').trim();
  const metaDesc = (document.querySelector('meta[name="description"]')?.getAttribute('content') || '').trim();
  const h1Nodes = Array.from(document.querySelectorAll('h1'));
  const h1Text = (h1Nodes[0]?.innerText || '').trim();
  const ogTitle = (document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '').trim();
  const ogImage = (document.querySelector('meta[property="og:image"]')?.getAttribute('content') || '').trim();
  const viewportMeta = (document.querySelector('meta[name="viewport"]')?.getAttribute('content') || '').trim();

  const scrollWidth = document.documentElement ? document.documentElement.scrollWidth : 0;
  const innerWidth = window.innerWidth || 0;

  // 1. Dead links & empty buttons (visible <a> tags, prioritizing header/nav/footer/social)
  const deadSamples = [];
  let deadCount = 0;
  const seenDead = new Set();
  const orderedAnchors = [
    ...document.querySelectorAll('header a, nav a, footer a, a[class*="social" i], [class*="social" i] a'),
    ...document.querySelectorAll('a'),
  ];
  for (const a of orderedAnchors) {
    if (seenDead.has(a)) continue;
    seenDead.add(a);

    const rect = a.getBoundingClientRect();
    const style = window.getComputedStyle(a);
    if (rect.width === 0 && rect.height === 0) continue;
    if (style.display === 'none' || style.visibility === 'hidden') continue;

    if (
      a.hasAttribute('onclick') ||
      a.hasAttribute('data-toggle') ||
      a.hasAttribute('data-bs-toggle') ||
      (a.getAttribute('role') || '').toLowerCase() === 'button'
    ) {
      continue;
    }

    const rawHref = (a.getAttribute('href') || '').trim();
    const isDead = rawHref === '' || rawHref === '#';
    if (!isDead) continue;

    deadCount += 1;
    if (deadSamples.length < 5) {
      const zone = a.closest('header, nav')
        ? 'Menu'
        : (a.closest('footer') ? 'Footer' : (a.closest('[class*="social" i]') ? 'MXH' : 'Trang'));
      const iconEl = a.querySelector('svg, i, img');
      const iconLabel = iconEl
        ? (iconEl.getAttribute('aria-label') || iconEl.getAttribute('data-lucide') || iconEl.getAttribute('alt') || iconEl.getAttribute('class') || 'icon')
        : '';
      const label = (a.innerText || a.getAttribute('aria-label') || a.getAttribute('title') || iconLabel || 'Link không nhãn')
        .replace(/\\s+/g, ' ').trim().slice(0, 50);
      deadSamples.push(`[${zone}] ${label} (href="${rawHref || ''}")`);
    }
  }

  // 2. Internal nav links (<header> / <nav>) up to 10
  const navLinks = [];
  const seenNav = new Set();
  for (const a of document.querySelectorAll('header a[href], nav a[href]')) {
    if (navLinks.length >= 10) break;
    const rawHref = (a.getAttribute('href') || '').trim();
    const lowHref = rawHref.toLowerCase();
    if (!rawHref || rawHref.startsWith('#') || lowHref.startsWith('javascript:') || lowHref.startsWith('mailto:') || lowHref.startsWith('tel:')) continue;
    try {
      const u = new URL(rawHref, location.href);
      if (u.origin !== location.origin) continue;
      u.hash = '';
      const cleanUrl = u.toString();
      if (seenNav.has(cleanUrl)) continue;
      seenNav.add(cleanUrl);
      const label = (a.innerText || a.getAttribute('aria-label') || a.getAttribute('title') || u.pathname || '/')
        .replace(/\\s+/g, ' ').trim().slice(0, 60);
      navLinks.push({ label, url: cleanUrl });
    } catch (e) {}
  }

  return {
    totalImages: (document.images || []).length,
    brokenImages,
    deadLinksCount: deadCount,
    deadLinksSamples: deadSamples,
    navLinks,
    seo: {
      title,
      meta_description: metaDesc,
      h1_count: h1Nodes.length,
      h1_text: h1Text,
      og_title: ogTitle,
      og_image: ogImage,
      viewport_meta: viewportMeta,
    },
    scrollWidth,
    innerWidth,
  };
}
"""


def normalize_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("URL không được để trống.")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.netloc or "." not in parsed.netloc and parsed.hostname != "localhost":
        raise ValueError("URL không hợp lệ. Ví dụ: https://example.com")
    return url


def _fmt_ms(ms: int) -> str:
    return f"{ms:,}".replace(",", ".")


def _goto_safely(page: Any, url: str) -> Any:
    try:
        return page.goto(url, wait_until="networkidle", timeout=25_000)
    except Exception:
        return page.goto(url, wait_until="load", timeout=25_000)


def audit_website(url: str, audit_id: str | None = None) -> dict[str, Any]:
    """
    Run a clean headless Chromium QA audit across Desktop (1440x900) and Mobile (390x844).
    Uses sync_playwright() so it can safely run via asyncio.to_thread() on Windows.
    """
    normalized_url = normalize_url(url)
    aid = audit_id or uuid.uuid4().hex[:12]
    AUDITS_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = AUDITS_DIR / f"{aid}.png"
    desktop_screenshot_path = AUDITS_DIR / f"{aid}_desktop.png"

    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[dict[str, Any]] = []
    seen_failed: set[tuple[int, str]] = set()

    def attach_listeners(page: Any, tag: str) -> None:
        def on_console(msg: Any) -> None:
            if msg.type == "error":
                text = (msg.text or "").strip()
                if text:
                    entry = f"[{tag}] {text[:240]}"
                    if entry not in console_errors:
                        console_errors.append(entry)

        def on_pageerror(err: Any) -> None:
            text = str(err).strip()
            if text:
                entry = f"[{tag}] {text[:240]}"
                if entry not in page_errors:
                    page_errors.append(entry)

        def on_response(resp: Any) -> None:
            try:
                status = resp.status
                if status >= 400:
                    key = (status, resp.url)
                    if key not in seen_failed:
                        seen_failed.add(key)
                        failed_requests.append(
                            {
                                "status": status,
                                "url": resp.url,
                                "type": resp.request.resource_type,
                                "viewport": tag,
                            }
                        )
            except Exception:
                pass

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("response", on_response)

    main_status = 0
    final_url = normalized_url
    load_time_ms = 0
    desktop_dom: dict[str, Any] = {}
    mobile_dom: dict[str, Any] = {}
    broken_nav_links: list[dict[str, Any]] = []
    nav_links_checked = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # 1. Desktop audit (1440x900)
            desktop_ctx = browser.new_context(
                viewport={"width": 1440, "height": 900},
                locale="vi-VN",
            )
            desktop_page = desktop_ctx.new_page()
            attach_listeners(desktop_page, "Desktop")

            t0 = time.perf_counter()
            resp = _goto_safely(desktop_page, normalized_url)
            desktop_page.wait_for_timeout(800)
            load_time_ms = int((time.perf_counter() - t0) * 1000)

            if resp is not None:
                main_status = resp.status
            final_url = desktop_page.url or normalized_url
            desktop_dom = desktop_page.evaluate(_DOM_INSPECT_JS)
            full_height = int(
                desktop_page.evaluate(
                    "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
                )
                or 0
            )
            if full_height > 4500:
                desktop_page.screenshot(
                    path=str(desktop_screenshot_path),
                    full_page=True,
                    clip={"x": 0, "y": 0, "width": 1440, "height": 4500},
                )
            else:
                desktop_page.screenshot(path=str(desktop_screenshot_path), full_page=True)

            for nav_item in (desktop_dom.get("navLinks") or [])[:10]:
                nav_url = nav_item.get("url") or ""
                if not nav_url:
                    continue
                nav_links_checked += 1
                try:
                    nav_resp = desktop_ctx.request.get(nav_url, timeout=5_000)
                    if nav_resp.status >= 400:
                        broken_nav_links.append(
                            {
                                "label": nav_item.get("label") or nav_url,
                                "url": nav_url,
                                "status": nav_resp.status,
                            }
                        )
                except Exception:
                    pass

            desktop_ctx.close()

            # 2. Mobile audit (390x844) + screenshot
            mobile_ctx = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
                locale="vi-VN",
            )
            mobile_page = mobile_ctx.new_page()
            attach_listeners(mobile_page, "Mobile")

            _goto_safely(mobile_page, normalized_url)
            mobile_page.wait_for_timeout(800)
            mobile_dom = mobile_page.evaluate(_DOM_INSPECT_JS)
            mobile_page.screenshot(path=str(screenshot_path), full_page=False)
            mobile_ctx.close()
        finally:
            browser.close()

    # Merge broken images across viewports
    broken_images = list(
        dict.fromkeys(
            (desktop_dom.get("brokenImages") or []) + (mobile_dom.get("brokenImages") or [])
        )
    )
    total_images = max(desktop_dom.get("totalImages", 0), mobile_dom.get("totalImages", 0))
    seo = desktop_dom.get("seo") or {}

    mobile_sw = int(mobile_dom.get("scrollWidth") or 0)
    mobile_iw = int(mobile_dom.get("innerWidth") or 390)
    mobile_overflow_px = max(0, mobile_sw - mobile_iw)
    mobile_overflow = mobile_overflow_px > 1

    critical: list[dict[str, str]] = []
    warning: list[dict[str, str]] = []
    passed: list[dict[str, str]] = []
    score = 100

    # --- HTTP Main Status ---
    if main_status >= 400:
        critical.append(
            {
                "title": f"Trang chính trả về lỗi HTTP {main_status}",
                "detail": final_url,
            }
        )
        score -= 35
    else:
        passed.append(
            {
                "title": f"Trang chính phản hồi tốt (HTTP {main_status or 200})",
                "detail": final_url,
            }
        )

    # --- JS Errors ---
    if page_errors:
        for err in page_errors[:8]:
            critical.append({"title": "Lỗi ngoại lệ JavaScript (PageError)", "detail": err})
        score -= min(25, 12 * len(page_errors))
    if console_errors:
        for err in console_errors[:8]:
            critical.append({"title": "Lỗi Console JavaScript", "detail": err})
        score -= min(20, 8 * len(console_errors))
    if not page_errors and not console_errors:
        passed.append(
            {
                "title": "Không có lỗi Console JavaScript",
                "detail": "Sạch lỗi trên cả Desktop (1440×900) và Mobile (390×844).",
            }
        )

    # --- Network >= 400 ---
    if failed_requests:
        for req in failed_requests[:10]:
            critical.append(
                {
                    "title": f"Tài nguyên lỗi HTTP {req['status']} ({req['type']})",
                    "detail": f"[{req['viewport']}] {req['url']}",
                }
            )
        score -= min(20, 6 * len(failed_requests))
    else:
        passed.append(
            {
                "title": "Tài nguyên mạng tải ổn định",
                "detail": "Không phát hiện request thất bại (HTTP >= 400).",
            }
        )

    # --- Broken Images ---
    if broken_images:
        for src in broken_images[:10]:
            critical.append({"title": "Hình ảnh bị vỡ (naturalWidth = 0)", "detail": src})
        score -= min(20, 8 * len(broken_images))
    else:
        passed.append(
            {
                "title": "Tất cả hình ảnh hiển thị bình thường",
                "detail": f"Đã kiểm tra {total_images} thẻ <img>, không có ảnh vỡ.",
            }
        )

    # --- Mobile Horizontal Overflow ---
    if mobile_overflow:
        critical.append(
            {
                "title": f"Bị tràn ngang trên Mobile (+{mobile_overflow_px}px)",
                "detail": f"scrollWidth={mobile_sw}px vượt quá viewport {mobile_iw}px (390×844).",
            }
        )
        score -= 15
    else:
        passed.append(
            {
                "title": "Không bị tràn ngang trên Mobile (390×844)",
                "detail": f"scrollWidth={mobile_sw}px vừa khít khung hình {mobile_iw}px.",
            }
        )

    # --- Load Time ---
    if load_time_ms >= 5000:
        warning.append(
            {
                "title": f"Thời gian tải trang chậm ({_fmt_ms(load_time_ms)} ms)",
                "detail": "Nên tối ưu tài nguyên để thời gian tải dưới 3.000 ms.",
            }
        )
        score -= 10
    elif load_time_ms >= 3000:
        warning.append(
            {
                "title": f"Thời gian tải trang trung bình ({_fmt_ms(load_time_ms)} ms)",
                "detail": "Có thể tối ưu thêm ảnh/script để đạt dưới 3.000 ms.",
            }
        )
        score -= 5
    else:
        passed.append(
            {
                "title": f"Tốc độ tải trang tốt ({_fmt_ms(load_time_ms)} ms)",
                "detail": "Tải hoàn tất nhanh hơn ngưỡng 3.000 ms.",
            }
        )

    # --- SEO & Social Tags ---
    title = seo.get("title", "")
    if not title:
        warning.append({"title": "Thiếu thẻ <title>", "detail": "Cần thêm tiêu đề trang cho SEO."})
        score -= 10
    elif len(title) < 10 or len(title) > 70:
        warning.append(
            {
                "title": f"Độ dài <title> chưa tối ưu ({len(title)} ký tự)",
                "detail": f'"{title}" — nên nằm trong khoảng 10–70 ký tự.',
            }
        )
        score -= 3
    else:
        passed.append({"title": "Thẻ <title> chuẩn SEO", "detail": f'"{title}" ({len(title)} ký tự)'})

    meta_desc = seo.get("meta_description", "")
    if not meta_desc:
        warning.append(
            {
                "title": "Thiếu thẻ meta description",
                "detail": "Nên bổ sung <meta name=\"description\"> để tối ưu hiển thị tìm kiếm.",
            }
        )
        score -= 6
    else:
        passed.append(
            {
                "title": "Có thẻ meta description",
                "detail": f"{meta_desc[:110]}{'…' if len(meta_desc) > 110 else ''}",
            }
        )

    h1_count = int(seo.get("h1_count") or 0)
    if h1_count == 0:
        warning.append({"title": "Thiếu thẻ tiêu đề <h1>", "detail": "Mỗi trang nên có đúng 1 thẻ <h1> chính."})
        score -= 6
    elif h1_count > 1:
        warning.append(
            {
                "title": f"Có nhiều hơn 1 thẻ <h1> ({h1_count} thẻ)",
                "detail": "Nên chỉ dùng 1 thẻ <h1> chính để rõ cấu trúc SEO.",
            }
        )
        score -= 3
    else:
        passed.append({"title": "Cấu trúc <h1> hợp lệ", "detail": seo.get("h1_text", "")[:100] or "1 thẻ <h1>"})

    og_title = seo.get("og_title", "")
    og_image = seo.get("og_image", "")
    if not og_title:
        warning.append({"title": "Thiếu thẻ og:title", "detail": "Cần cho xem trước đẹp khi chia sẻ mạng xã hội."})
        score -= 4
    if not og_image:
        warning.append({"title": "Thiếu thẻ og:image", "detail": "Cần ảnh thumbnail khi chia sẻ link lên Facebook/Threads/Telegram."})
        score -= 4
    if og_title and og_image:
        passed.append({"title": "Đầy đủ thẻ Open Graph (og:title, og:image)", "detail": og_title[:100]})

    # --- Dead Links & Empty Buttons ---
    dead_links_count = int(desktop_dom.get("deadLinksCount") or 0)
    dead_links_samples = desktop_dom.get("deadLinksSamples") or []
    if dead_links_count > 0:
        warning.append(
            {
                "title": f"Phát hiện {dead_links_count} nút/link chết (href rỗng hoặc #)",
                "detail": "; ".join(dead_links_samples[:5]),
            }
        )
        score -= min(10, 2 * dead_links_count)
    else:
        passed.append(
            {
                "title": "Không có nút/link chết (href rỗng/#)",
                "detail": "Các thẻ liên kết hiển thị trên trang đều có đường dẫn hợp lệ.",
            }
        )

    # --- Menu / Navigation Health ---
    if broken_nav_links:
        for nav_err in broken_nav_links[:5]:
            critical.append(
                {
                    "title": f"Mục Menu bị lỗi HTTP {nav_err['status']}: {nav_err['label']}",
                    "detail": nav_err["url"],
                }
            )
        score -= min(20, 8 * len(broken_nav_links))
    elif nav_links_checked > 0:
        passed.append(
            {
                "title": f"Thanh Menu khỏe mạnh ({nav_links_checked} link nội bộ)",
                "detail": "Tất cả liên kết điều hướng chính đều phản hồi HTTP < 400.",
            }
        )

    # --- HTTPS & Cross-domain Redirect ---
    orig_host = (urlparse(normalized_url).hostname or "").lower().removeprefix("www.")
    final_parsed = urlparse(final_url)
    final_host = (final_parsed.hostname or "").lower().removeprefix("www.")
    if final_parsed.scheme != "https":
        warning.append(
            {
                "title": "Thiếu bảo mật HTTPS (đang dùng HTTP)",
                "detail": f"URL cuối cùng là {final_url} — nên bật chứng chỉ SSL/HTTPS.",
            }
        )
        score -= 8
    else:
        passed.append({"title": "Kết nối an toàn HTTPS", "detail": final_url})

    if orig_host and final_host and orig_host != final_host:
        warning.append(
            {
                "title": f"Chuyển hướng sang tên miền khác ({final_host})",
                "detail": f"Từ {orig_host} chuyển hướng sang {final_url}",
            }
        )

    health_score = max(0, min(100, score))

    return {
        "audit_id": aid,
        "url": normalized_url,
        "final_url": final_url,
        "http_status": main_status,
        "load_time_ms": load_time_ms,
        "health_score": health_score,
        "mobile_overflow": mobile_overflow,
        "mobile_overflow_px": mobile_overflow_px,
        "screenshot_url": f"/static/audits/{aid}.png",
        "desktop_screenshot_url": f"/static/audits/{aid}_desktop.png",
        "seo": seo,
        "critical": critical,
        "warning": warning,
        "passed": passed,
        "summary": {
            "critical_count": len(critical),
            "warning_count": len(warning),
            "passed_count": len(passed),
        },
    }


_VISUAL_REVIEW_PROMPT = """Bạn là chuyên gia QA & UI/UX Designer cao cấp. Hãy quan sát kỹ ảnh chụp màn hình giao diện web (Desktop 1440×900 và/hoặc Mobile 390×844) của trang: {url}

Hãy "nhìn bằng mắt thật" và soi các lỗi thẩm mỹ, hiển thị mà kiểm thử DOM thuần không phát hiện được:
1. Lỗi vỡ dấu / lỗi font tiếng Việt (ví dụ: dấu sắc/huyền/hỏi/ngã/nặng bị tách rời khỏi chữ cái, sai fallback font, ký tự lạ) hoặc sai chính tả tiếng Việt rõ rệt.
2. Bố cục dính sát viền màn hình, thiếu khoảng thở (padding/margin), chữ đè lên nhau, rớt chữ/cắt chữ (xuống dòng bất thường hoặc bị cắt cụt nội dung), tràn khung.
3. Độ tương phản màu chữ khó đọc, khoảng trắng thừa bất thường, hoặc thiếu tính đồng đều về màu sắc/căn lề giữa các thẻ (card) và nút bấm.

Trả về DUY NHẤT một JSON hợp lệ bằng tiếng Việt (QUAN TRỌNG: toàn bộ nội dung "summary", "title", "detail" BẮT BUỘC viết bằng tiếng Việt có dấu 100%, tuyệt đối không viết tiếng Anh) theo đúng cấu trúc sau (không thêm markdown hay giải thích ngoài JSON):
{{
  "ux_score": 85,
  "summary": "Nhận xét tổng quan ngắn gọn 1-2 câu về thẩm mỹ và trải nghiệm thị giác của giao diện.",
  "findings": [
    {{
      "severity": "Nghiêm trọng | Cảnh báo | Gợi ý",
      "device": "Desktop | Mobile | Cả hai",
      "title": "Tên vấn đề ngắn gọn",
      "detail": "Mô tả chi tiết vị trí và cách khắc phục"
    }}
  ]
}}
Lưu ý: Nếu giao diện đẹp, sạch sẽ, vẫn có thể đưa 1-2 mục "Gợi ý" nhỏ hoặc để findings ít mục, không bịa lỗi không tồn tại trên ảnh."""

_VALID_SEVERITIES = ("Nghiêm trọng", "Cảnh báo", "Gợi ý")
_VALID_DEVICES = ("Desktop", "Mobile", "Cả hai")


class VisualReviewError(RuntimeError):
    """Lỗi có mã HTTP gọn gàng khi gọi chuỗi AI Vision."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_json_response(raw_text: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", cleaned)
        if not match:
            raise ValueError("Phản hồi AI không chứa JSON hợp lệ.")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError("Phản hồi AI không phải JSON object.")
    return data


def _normalize_visual_review(data: dict[str, Any], model_used: str) -> dict[str, Any]:
    try:
        ux_score = int(round(float(data.get("ux_score", 0))))
    except (TypeError, ValueError):
        ux_score = 0
    ux_score = max(0, min(100, ux_score))
    summary = str(data.get("summary") or "").strip() or "Đã hoàn tất đánh giá giao diện bằng AI Vision."

    findings: list[dict[str, str]] = []
    for item in data.get("findings") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        detail = str(item.get("detail") or "").strip()
        if not title and not detail:
            continue
        sev = str(item.get("severity") or "Gợi ý").strip()
        if sev not in _VALID_SEVERITIES:
            low = sev.lower()
            if "nghiêm" in low or "nặng" in low or "crit" in low:
                sev = "Nghiêm trọng"
            elif "cảnh" in low or "warn" in low:
                sev = "Cảnh báo"
            else:
                sev = "Gợi ý"
        dev = str(item.get("device") or "Cả hai").strip()
        if dev not in _VALID_DEVICES:
            low_d = dev.lower()
            if "desk" in low_d:
                dev = "Desktop"
            elif "mob" in low_d:
                dev = "Mobile"
            else:
                dev = "Cả hai"
        findings.append(
            {
                "severity": sev,
                "device": dev,
                "title": title or "Ghi nhận UI/UX",
                "detail": detail,
            }
        )

    return {
        "ux_score": ux_score,
        "summary": summary,
        "findings": findings,
        "model_used": model_used,
    }


def _encode_screenshot_for_vision(img_path: Path) -> tuple[str, str]:
    """Nén/resize ảnh trên RAM bằng Pillow (max width 1024px, max height 2400px, JPEG q=80)."""
    raw_bytes = img_path.read_bytes()
    if Image is None:
        return base64.b64encode(raw_bytes).decode("ascii"), "image/png"
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            im = im.convert("RGB")
            max_w, max_h = 1024, 2400
            if im.width > max_w:
                new_h = max(1, int(round(im.height * max_w / im.width)))
                im = im.resize((max_w, new_h), Image.Resampling.LANCZOS)
            if im.height > max_h:
                im = im.crop((0, 0, im.width, max_h))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"
    except Exception:
        return base64.b64encode(raw_bytes).decode("ascii"), "image/png"


def _describe_http_error(model: str, exc: Exception) -> tuple[int, str]:
    if isinstance(exc, requests.Timeout):
        return 504, f"{model}: quá thời gian chờ 25s"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code == 429:
            return 429, f"{model}: hết lượt miễn phí (429)"
        if code in (400, 413):
            return code, f"{model}: ảnh hoặc dữ liệu quá lớn ({code})"
        if code in (401, 403):
            return code, f"{model}: API key không hợp lệ hoặc bị từ chối ({code})"
        return code, f"{model}: lỗi máy chủ HTTP {code}"
    if isinstance(exc, requests.RequestException):
        return 502, f"{model}: lỗi kết nối mạng"
    return 502, f"{model}: phản hồi không hợp lệ"


def run_visual_review(audit_id: str, url: str = "") -> dict[str, Any]:
    """Dùng chuỗi AI Vision 3 tầng đánh giá UI/UX từ ảnh chụp Desktop & Mobile."""
    load_dotenv(override=True)
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if "your_gemini" in gemini_key.lower():
        gemini_key = ""
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if "your_openrouter" in openrouter_key.lower():
        openrouter_key = ""

    if not gemini_key and not openrouter_key:
        raise VisualReviewError(
            "Chưa cấu hình GEMINI_API_KEY hoặc OPENROUTER_API_KEY trong file .env.",
            status_code=400,
        )

    desktop_path = AUDITS_DIR / f"{audit_id}_desktop.png"
    mobile_path = AUDITS_DIR / f"{audit_id}.png"
    prompt_text = _VISUAL_REVIEW_PROMPT.format(url=url or "(không rõ URL)")

    encoded_images: list[tuple[str, str, str]] = []
    for label, img_path in (("Ảnh Desktop (1440×900):", desktop_path), ("Ảnh Mobile (390×844):", mobile_path)):
        if img_path.exists() and img_path.is_file():
            b64, mime = _encode_screenshot_for_vision(img_path)
            encoded_images.append((label, b64, mime))

    if not encoded_images:
        raise VisualReviewError(
            "Không tìm thấy ảnh chụp màn hình Desktop/Mobile để AI phân tích.",
            status_code=404,
        )

    errors: list[str] = []
    codes: list[int] = []

    if gemini_key:
        gemini_parts: list[dict[str, Any]] = [{"text": prompt_text}]
        for label, b64, mime in encoded_images:
            gemini_parts.append({"text": label})
            gemini_parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        gemini_headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": gemini_key,
        }
        gemini_payload = {
            "contents": [{"parts": gemini_parts}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        for model in ("gemini-4-hydrogen", "gemini-3.6-flash"):
            endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = requests.post(endpoint, json=gemini_payload, headers=gemini_headers, timeout=(5, 20))
                resp.raise_for_status()
                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError("không trả về nội dung")
                cand_parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in cand_parts if isinstance(p, dict))
                parsed = _parse_json_response(text)
                return _normalize_visual_review(parsed, model)
            except Exception as exc:  # noqa: BLE001
                code, msg = _describe_http_error(model, exc)
                codes.append(code)
                errors.append(msg)
                continue

    if openrouter_key:
        or_content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        for label, b64, mime in encoded_images:
            or_content.append({"type": "text", "text": label})
            or_content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        or_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {openrouter_key}",
        }
        or_payload = {
            "model": "openrouter/free",
            "temperature": 0.2,
            "messages": [{"role": "user", "content": or_content}],
        }
        try:
            resp = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                json=or_payload,
                headers=or_headers,
                timeout=(8, 35),
            )
            resp.raise_for_status()
            body = resp.json()
            choices = body.get("choices") or []
            if not choices:
                raise RuntimeError("không trả về nội dung")
            text = str(((choices[0].get("message") or {}).get("content")) or "")
            parsed = _parse_json_response(text)
            return _normalize_visual_review(parsed, "openrouter/free")
        except Exception as exc:  # noqa: BLE001
            code, msg = _describe_http_error("openrouter/free", exc)
            codes.append(code)
            errors.append(msg)

    final_status = 429 if codes and all(c == 429 for c in codes) else (504 if codes and all(c == 504 for c in codes) else 502)
    raise VisualReviewError(
        "Cả 3 tầng AI Vision đều không phản hồi được (" + "; ".join(errors) + ").",
        status_code=final_status,
    )


visual_review_website = run_visual_review
