import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent.parent
AUDITS_DIR = BASE_DIR / "static" / "audits"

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

  return {
    totalImages: (document.images || []).length,
    brokenImages,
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
