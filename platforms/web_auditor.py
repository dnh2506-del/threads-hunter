import base64
import io
import ipaddress
import json
import os
import re
import socket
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
  const docHeight = Math.max(
    document.body ? document.body.scrollHeight : 0,
    document.documentElement ? document.documentElement.scrollHeight : 0
  );

  // 1. Broken images (only valid src, ignoring hidden lazy-load images)
  const brokenImages = [];
  const seenBrokenImg = new Set();
  for (const img of Array.from(document.images || [])) {
    const rawSrc = (img.getAttribute('src') || '').trim();
    const currentSrc = (img.currentSrc || '').trim();
    const resolvedSrc = currentSrc || (rawSrc ? img.src : '');
    if (
      !resolvedSrc ||
      rawSrc === '#' ||
      rawSrc.toLowerCase().startsWith('javascript:') ||
      resolvedSrc === 'about:blank'
    ) {
      continue;
    }
    if (!rawSrc && currentSrc === location.href) continue;

    const style = window.getComputedStyle(img);
    const isLazy =
      (img.getAttribute('loading') || '').toLowerCase() === 'lazy' ||
      img.hasAttribute('data-src') ||
      img.hasAttribute('data-lazy-src') ||
      img.hasAttribute('data-original');
    const isHidden =
      style.display === 'none' ||
      style.visibility === 'hidden' ||
      (img.offsetParent === null && style.position !== 'fixed');
    if (isLazy && isHidden) continue;

    if (img.complete && img.naturalWidth === 0) {
      if (!seenBrokenImg.has(resolvedSrc)) {
        seenBrokenImg.add(resolvedSrc);
        brokenImages.push(resolvedSrc);
      }
    }
  }

  const title = (document.title || '').trim();
  const metaDesc = (document.querySelector('meta[name="description"]')?.getAttribute('content') || '').trim();
  const h1Nodes = Array.from(document.querySelectorAll('h1'));
  const h1Text = (h1Nodes[0]?.innerText || '').trim();
  const ogTitle = (document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '').trim();
  const ogImage = (document.querySelector('meta[property="og:image"]')?.getAttribute('content') || '').trim();
  const viewportMeta = (document.querySelector('meta[name="viewport"]')?.getAttribute('content') || '').trim();

  const scrollWidth = document.documentElement ? document.documentElement.scrollWidth : 0;
  const innerWidth = window.innerWidth || 0;

  // Helpers: Zone detection & smart icon naming
  const hasFixedAncestor = (el) => {
    let cur = el;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const tag = (cur.tagName || '').toLowerCase();
      if (tag === 'header' || tag === 'nav' || tag === 'footer') return false;
      const st = window.getComputedStyle(cur);
      if (st.position === 'fixed') return true;
      cur = cur.parentElement;
    }
    return false;
  };

  const detectZone = (el) => {
    if (el.closest('footer, [role="contentinfo"], [id*="footer" i], [class*="footer" i]')) {
      return 'Footer';
    }
    if (el.closest('header, nav, [role="banner"], [role="navigation"], [id*="header" i], [class*="navbar" i], [class*="main-menu" i], [class*="top-bar" i]')) {
      return 'Header / Menu';
    }
    const cls = typeof el.className === 'string' ? el.className : '';
    if (
      hasFixedAncestor(el) ||
      /(?:float|floating|fixed-btn|fab|back-to-top|scroll-top|hotline-bar|contact-fixed)/i.test(cls) ||
      el.closest('[class*="float" i], [class*="back-to-top" i], [class*="scroll-top" i], [class*="fixed-contact" i]')
    ) {
      return 'Nút nổi';
    }
    const rect = el.getBoundingClientRect();
    const absTop = rect.top + (window.scrollY || 0);
    if (absTop >= 0 && absTop < 130) return 'Header / Menu';
    if (docHeight > 1000 && absTop > docHeight - 360) return 'Footer';
    return 'Thân trang';
  };

  const PLATFORM_MAP = [
    [/x-twitter|twitter|\\bfa-x\\b/i, 'Biểu tượng Twitter'],
    [/youtube|\\byt-icon\\b|\\bfa-yt\\b/i, 'Biểu tượng YouTube'],
    [/facebook|\\bfb-icon\\b|\\bfa-fb\\b/i, 'Biểu tượng Facebook'],
    [/instagram|\\big-icon\\b/i, 'Biểu tượng Instagram'],
    [/tiktok/i, 'Biểu tượng TikTok'],
    [/zalo/i, 'Biểu tượng Zalo'],
    [/linkedin/i, 'Biểu tượng LinkedIn'],
    [/pinterest/i, 'Biểu tượng Pinterest'],
    [/telegram/i, 'Biểu tượng Telegram'],
    [/whatsapp/i, 'Biểu tượng WhatsApp'],
    [/messenger/i, 'Biểu tượng Messenger'],
    [/phone|hotline|\\bcall\\b|\\btel\\b/i, 'Biểu tượng Điện thoại'],
    [/\\bmail\\b|email|envelope/i, 'Biểu tượng Email'],
    [/search|magnifying/i, 'Biểu tượng Tìm kiếm'],
    [/cart|shopping-bag|shopping-cart/i, 'Biểu tượng Giỏ hàng'],
    [/chevron-up|arrow-up|back-to-top|scroll-top/i, 'Nút lên đầu trang'],
  ];

  const matchPlatform = (blob) => {
    if (!blob) return '';
    for (const [rx, label] of PLATFORM_MAP) {
      if (rx.test(blob)) return label;
    }
    return '';
  };

  const getAnchorLabel = (a) => {
    const text = (a.innerText || '').replace(/\\s+/g, ' ').trim();
    if (text) return text.slice(0, 60);

    const aria = (a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
    if (aria) {
      const mapped = matchPlatform(aria);
      return mapped && aria.length <= 22 ? mapped : aria.slice(0, 60);
    }

    const titleAttr = (a.getAttribute('title') || '').replace(/\\s+/g, ' ').trim();
    if (titleAttr) {
      const mapped = matchPlatform(titleAttr);
      return mapped && titleAttr.length <= 22 ? mapped : titleAttr.slice(0, 60);
    }

    const img = a.querySelector('img');
    if (img) {
      const alt = (img.getAttribute('alt') || '').replace(/\\s+/g, ' ').trim();
      if (alt) return alt.slice(0, 60);
    }

    const hints = [];
    if (typeof a.className === 'string') hints.push(a.className);
    if (a.id) hints.push(a.id);
    for (const node of a.querySelectorAll('i, svg, span, img, use, path, title')) {
      if (node.tagName.toLowerCase() === 'title' && node.textContent) {
        hints.push(node.textContent);
      }
      const nCls = typeof node.className === 'string' ? node.className : (node.getAttribute('class') || '');
      if (nCls) hints.push(nCls);
      for (const attr of ['aria-label', 'title', 'data-lucide', 'data-icon', 'alt', 'src', 'href', 'xlink:href', 'id']) {
        const val = node.getAttribute(attr);
        if (val) hints.push(val);
      }
    }
    const platform = matchPlatform(hints.join(' '));
    if (platform) return platform;
    if (a.querySelector('svg, i, img')) return 'Nút biểu tượng không nhãn';
    return 'Link không nhãn';
  };

  // 2. Dead links & empty buttons (100% full scan, no 5-item cap)
  const deadLinksList = [];
  const seenDeadEl = new Set();
  const orderedAnchors = [
    ...document.querySelectorAll('header a, nav a, footer a, a[class*="social" i], [class*="social" i] a'),
    ...document.querySelectorAll('a'),
  ];

  for (const a of orderedAnchors) {
    if (seenDeadEl.has(a)) continue;
    seenDeadEl.add(a);

    if (!a.hasAttribute('href') && (a.id || a.getAttribute('name'))) continue;

    const rect = a.getBoundingClientRect();
    const style = window.getComputedStyle(a);
    if (rect.width === 0 && rect.height === 0) continue;
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) continue;

    // Skip sr-only / visually-hidden / skip-to-content links
    const selfCls = typeof a.className === 'string' ? a.className : '';
    const skipText = (a.innerText || a.getAttribute('aria-label') || '').trim();
    if (
      /\\b(sr-only|visually-hidden|screen-reader-text|skip-link|skip-to-content)\\b/i.test(selfCls) ||
      a.closest('.sr-only, .visually-hidden, .screen-reader-text, .skip-link') ||
      (rect.width <= 1 && rect.height <= 1) ||
      /^(skip to (main )?content|bỏ qua nội dung)/i.test(skipText)
    ) {
      continue;
    }

    // Skip real tab/modal/interactive UI triggers
    const role = (a.getAttribute('role') || '').toLowerCase();
    const rawOnclick = (a.getAttribute('onclick') || '').trim().toLowerCase();
    const hasValidOnclick =
      rawOnclick.length > 0 &&
      !/^(return\\s+false;?|void\\(0\\);?|javascript:void\\(0\\);?|;+)$/.test(rawOnclick);
    if (
      a.hasAttribute('data-bs-toggle') ||
      a.hasAttribute('data-toggle') ||
      a.hasAttribute('data-bs-target') ||
      a.hasAttribute('data-target') ||
      role === 'tab' ||
      a.hasAttribute('aria-controls') ||
      hasValidOnclick
    ) {
      continue;
    }

    const rawHref = (a.getAttribute('href') || '').trim();
    const normHref = rawHref.replace(/\\s+/g, '').toLowerCase();
    const isDead =
      normHref === '' ||
      normHref === '#' ||
      normHref === '#!' ||
      normHref === 'javascript:void(0)' ||
      normHref === 'javascript:void(0);' ||
      normHref === 'javascript:;' ||
      normHref === 'javascript:';
    if (!isDead) continue;

    const zone = detectZone(a);
    const label = getAnchorLabel(a);
    deadLinksList.push(`[${zone}] ${label} (href="${rawHref}")`);
  }

  // 3. Empty price tags (currency symbol without any preceding number)
  const emptyPrices = [];
  const seenPriceContainers = new Set();
  const bareCurrencyRe = /^(?:(?:giá|chỉ từ|từ|ưu đãi|price|from)\\s*:?\\s*)?(?:đ|₫|vnđ|vnd)(?:\\s*\\/\\s*(?:đêm|người|khách|cái|sp|ngày|tháng|năm|phòng|vé|tour|lượt|bộ))?$/i;
  const currencyWordOnlyRe = /^(?:vnđ|vnd|đ|₫)$/i;
  const skipPriceTags = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'OPTION', 'SELECT', 'INPUT', 'TEXTAREA', 'CODE', 'PRE', 'SVG', 'PATH', 'META', 'LINK', 'TITLE']);
  const inlineWrapperTags = new Set(['SPAN', 'BDI', 'STRONG', 'B', 'INS', 'DEL', 'SMALL', 'EM', 'SUP', 'SUB', 'A']);

  const findCardContext = (el) => {
    const card = el.closest('article, li, tr, [class*="product" i], [class*="card" i], [class*="hotel" i], [class*="tour" i], [class*="room" i], [class*="item" i], [class*="post" i], [class*="box" i]');
    if (card && card !== document.body && card !== document.documentElement) {
      const heading = card.querySelector('h1, h2, h3, h4, h5, h6, [class*="title" i], [class*="name" i]');
      const headingText = (heading?.innerText || '').replace(/\\s+/g, ' ').trim();
      if (headingText && headingText.length >= 2) return headingText.slice(0, 70);
      const link = card.querySelector('a[title], a');
      const linkText = (link?.getAttribute('title') || link?.innerText || '').replace(/\\s+/g, ' ').trim();
      if (linkText && linkText.length >= 2 && !bareCurrencyRe.test(linkText)) return linkText.slice(0, 70);
      const img = card.querySelector('img[alt]');
      const alt = (img?.getAttribute('alt') || '').replace(/\\s+/g, ' ').trim();
      if (alt && alt.length >= 2) return alt.slice(0, 70);
    }
    const sec = el.closest('section, div');
    if (sec) {
      const h = sec.querySelector('h1, h2, h3, h4, h5');
      const ht = (h?.innerText || '').replace(/\\s+/g, ' ').trim();
      if (ht && ht.length >= 2) return ht.slice(0, 70);
    }
    return 'Mục không rõ tiêu đề';
  };

  for (const el of document.querySelectorAll('span, div, p, strong, b, bdi, ins, del, small, td, dd, label, a, em')) {
    if (skipPriceTags.has(el.tagName)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) continue;

    const rawText = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!rawText || rawText.length > 35) continue;
    if (/\\d/.test(rawText)) continue;
    if (!bareCurrencyRe.test(rawText)) continue;
    if (el.closest('[class*="currency-switch" i], [class*="lang" i], [class*="switcher" i], select')) continue;

    let container = el;
    let cur = el.parentElement;
    let hops = 0;
    const elIsInline = inlineWrapperTags.has(el.tagName);
    while (cur && cur !== document.body && hops < 3) {
      if (cur.querySelector('h1, h2, h3, h4, h5, h6, img')) break;
      const cText = (cur.innerText || '').replace(/\\s+/g, ' ').trim();
      const cCls = typeof cur.className === 'string' ? cur.className : '';
      const isPriceBox = /price|amount|cost|gia|money|rate|fee|total|subtotal|currency/i.test(cCls);
      const curIsInline = inlineWrapperTags.has(cur.tagName);
      const canClimbToBlock = elIsInline && ['P', 'DIV', 'TD', 'DD'].includes(cur.tagName);
      if ((isPriceBox || curIsInline || canClimbToBlock) && cText.length <= 60) {
        container = cur;
        if (/\\d/.test(cText) || /liên hệ|miễn phí|thỏa thuận|free|contact/i.test(cText)) {
          break;
        }
        if (isPriceBox) break;
      } else {
        break;
      }
      cur = cur.parentElement;
      hops += 1;
    }

    const containerText = (container.innerText || '').replace(/\\s+/g, ' ').trim();
    if (/\\d/.test(containerText)) continue;
    if (/liên hệ|miễn phí|thỏa thuận|free|contact|usd|eur/i.test(containerText)) continue;
    if (/đơn vị|tiền tệ|currency/i.test(containerText)) continue;
    if (currencyWordOnlyRe.test(rawText) && el.closest('th, thead')) continue;

    if (seenPriceContainers.has(container)) continue;
    seenPriceContainers.add(container);

    const zone = detectZone(container);
    const cardName = findCardContext(container);
    const shown = containerText.slice(0, 30);
    emptyPrices.push(`[${zone}] ${cardName} - hiển thị "${shown}" (trống số tiền)`);
  }

  // 4. Internal nav links (<header> / <nav>) up to 10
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
    deadLinksCount: deadLinksList.length,
    deadLinksList,
    emptyPrices,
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


def _ip_is_private(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def _is_blocked_host(host: str) -> bool:
    clean = (host or "").strip().lower().rstrip(".")
    if not clean:
        return True
    if clean in {"localhost", "localhost.localdomain"} or clean.endswith(".localhost") or clean.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(clean)
        return _ip_is_private(clean)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, None)
    except socket.gaierror:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        resolved_ip = sockaddr[0].split("%", 1)[0]
        if _ip_is_private(resolved_ip):
            return True
    return False


def normalize_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("URL không được để trống.")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.netloc or "." not in parsed.netloc and parsed.hostname != "localhost":
        raise ValueError("URL không hợp lệ. Ví dụ: https://example.com")
    if _is_blocked_host(parsed.hostname or ""):
        raise ValueError(
            "Không thể kiểm thử địa chỉ nội bộ/riêng tư (localhost, 192.168.x.x, 10.x.x.x...)."
        )
    return url


def _fmt_ms(ms: int) -> str:
    return f"{ms:,}".replace(",", ".")


def _sanitize_vi_punctuation(text: str) -> str:
    """Chuẩn hóa dấu câu tiếng Việt: chỉ dùng dấu trừ ngắn (-) và ngoặc kép chuẩn (\"...\")."""
    if not text:
        return ""
    cleaned = text.replace("\u2014", "-").replace("\u2013", "-")
    cleaned = cleaned.replace("\u201c", '"').replace("\u201d", '"')
    cleaned = re.sub(r"\s+-\s+", " - ", cleaned)
    return cleaned.strip()


def _make_finding(
    title: str,
    impact: str = "",
    items: list[str] | None = None,
    detail: str = "",
) -> dict[str, Any]:
    clean_items = [_sanitize_vi_punctuation(x) for x in (items or []) if x]
    clean_impact = _sanitize_vi_punctuation(impact)
    clean_detail = _sanitize_vi_punctuation(detail or clean_impact)
    return {
        "title": _sanitize_vi_punctuation(title),
        "impact": clean_impact,
        "items": clean_items,
        "detail": clean_detail,
    }


def _cap_items(items: list[str], limit: int = 30, unit: str = "mục") -> list[str]:
    if len(items) <= limit:
        return list(items)
    extra = len(items) - limit
    return list(items[:limit]) + [f"...và {extra} {unit} khác"]


_RESOURCE_TYPE_VI = {
    "image": "Ảnh",
    "script": "Script",
    "stylesheet": "CSS",
    "font": "Font",
    "xhr": "API",
    "fetch": "API",
    "media": "Media",
    "document": "Tài liệu",
}


def _classify_js_errors(errors: list[str], is_pageerror: bool) -> list[dict[str, Any]]:
    """Nhóm các lỗi JS/Console theo nguyên nhân dễ hiểu bằng tiếng Việt."""
    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def add_bucket(key: str, title: str, impact: str, entry: str) -> None:
        if key not in buckets:
            buckets[key] = {"title": title, "impact": impact, "items": []}
            order.append(key)
        if entry not in buckets[key]["items"]:
            buckets[key]["items"].append(entry)

    for err in errors:
        low = err.lower()
        if "$ is not defined" in low or "jquery is not defined" in low or "jquery" in low and "not a function" in low:
            add_bucket(
                "jquery",
                "Lỗi JavaScript: Thiếu thư viện jQuery",
                "Thiếu hoặc nạp sai thứ tự jQuery có thể làm hỏng slider, menu sổ xuống hoặc form đặt hàng; hãy nạp jQuery trước các file script phụ thuộc.",
                err,
            )
        elif "cannot read properties of null" in low or "cannot read properties of undefined" in low or "cannot read property" in low:
            add_bucket(
                "null_ref",
                "Lỗi JavaScript: Truy cập phần tử không tồn tại",
                "Script đang gọi vào phần tử HTML chưa có trên trang, dễ làm kẹt nút bấm hoặc ngắt tính năng; hãy kiểm tra tồn tại phần tử trước khi thao tác.",
                err,
            )
        elif "syntaxerror" in low or "unexpected token" in low:
            add_bucket(
                "syntax",
                "Lỗi cú pháp JavaScript",
                "Đoạn mã bị sai cú pháp sẽ khiến trình duyệt dừng chạy toàn bộ file script liên quan; hãy kiểm tra lại mã nguồn tại vị trí báo lỗi.",
                err,
            )
        elif "cors" in low or "access-control-allow-origin" in low:
            add_bucket(
                "cors",
                "Lỗi bảo mật CORS khi tải tài nguyên",
                "Trình duyệt chặn tài nguyên từ tên miền khác do thiếu quyền CORS; hãy cấu hình header Access-Control-Allow-Origin trên máy chủ đích.",
                err,
            )
        elif "mixed content" in low or "requested an insecure" in low:
            add_bucket(
                "mixed",
                "Lỗi nội dung hỗn hợp (Mixed Content HTTP/HTTPS)",
                "Trang HTTPS đang gọi tài nguyên qua HTTP không an toàn nên bị chặn; hãy đổi toàn bộ đường dẫn tài nguyên sang HTTPS.",
                err,
            )
        else:
            if is_pageerror:
                add_bucket(
                    "pageerror",
                    "Lỗi ngoại lệ JavaScript trên trang",
                    "Lỗi thực thi JavaScript có thể làm hỏng thao tác người dùng hoặc chức năng tương tác; hãy kiểm tra các dòng lỗi chi tiết bên dưới.",
                    err,
                )
            else:
                add_bucket(
                    "console",
                    "Lỗi Console trình duyệt",
                    "Trình duyệt ghi nhận cảnh báo lỗi trong Console có thể ảnh hưởng tính năng trang; hãy kiểm tra chi tiết bên dưới để xử lý.",
                    err,
                )

    result: list[dict[str, Any]] = []
    for key in order:
        b = buckets[key]
        result.append(
            _make_finding(
                title=b["title"],
                impact=b["impact"],
                items=_cap_items(b["items"], limit=15, unit="lỗi"),
            )
        )
    return result


def _auto_scroll_and_wait_images(
    page: Any,
    step_px: int = 600,
    step_delay_ms: int = 250,
    max_steps: int = 25,
    img_wait_ms: int = 2000,
) -> None:
    """Cuộn toàn trang từng nhịp để kích hoạt ảnh lazy-load rồi quay về đỉnh trang trước khi chụp."""
    try:
        current_y = 0
        for _ in range(max_steps):
            metrics = page.evaluate(
                """() => ({
                    innerHeight: window.innerHeight || 800,
                    scrollHeight: Math.max(
                        document.body ? document.body.scrollHeight : 0,
                        document.documentElement ? document.documentElement.scrollHeight : 0
                    )
                })"""
            )
            scroll_height = int(metrics.get("scrollHeight") or 0)
            inner_height = int(metrics.get("innerHeight") or 800)
            if current_y + inner_height >= scroll_height:
                break
            next_y = min(current_y + step_px, max(0, scroll_height - inner_height))
            if next_y <= current_y:
                break
            current_y = next_y
            page.evaluate("(y) => window.scrollTo(0, y)", current_y)
            page.wait_for_timeout(step_delay_ms)

        try:
            page.wait_for_function(
                """() => {
                    const imgs = Array.from(document.images || []);
                    return imgs.every(img => {
                        const rawSrc = (img.getAttribute('src') || '').trim();
                        const src = (img.currentSrc || rawSrc).trim();
                        if (!src || src.startsWith('data:') || src === '#') return true;
                        const style = window.getComputedStyle(img);
                        const isHidden = style.display === 'none' || style.visibility === 'hidden';
                        if (isHidden) return true;
                        return img.complete;
                    });
                }""",
                timeout=img_wait_ms,
            )
        except Exception:
            pass

        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(400)
    except Exception:
        pass


def _goto_safely(page: Any, url: str) -> Any:
    try:
        return page.goto(url, wait_until="networkidle", timeout=25_000)
    except Exception:
        return page.goto(url, wait_until="load", timeout=25_000)


def _capture_full_page(page: Any, target_path: Path, width: int, max_height: int) -> None:
    full_height = int(
        page.evaluate(
            "() => Math.max(document.body?.scrollHeight || 0, document.documentElement?.scrollHeight || 0)"
        )
        or 0
    )
    if full_height > max_height:
        page.screenshot(
            path=str(target_path),
            full_page=True,
            clip={"x": 0, "y": 0, "width": width, "height": max_height},
        )
    else:
        page.screenshot(path=str(target_path), full_page=True)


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

    console_errors: list[tuple[str, str]] = []
    seen_console: set[tuple[str, str]] = set()
    page_errors: list[str] = []
    failed_requests_map: dict[tuple[int, str], dict[str, Any]] = {}

    def attach_listeners(page: Any, tag: str) -> None:
        def on_console(msg: Any) -> None:
            if msg.type == "error":
                text = (msg.text or "").strip()
                if text:
                    key = (tag, text[:240])
                    if key not in seen_console:
                        seen_console.add(key)
                        console_errors.append(key)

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
                    if key not in failed_requests_map:
                        failed_requests_map[key] = {
                            "status": status,
                            "url": resp.url,
                            "type": resp.request.resource_type,
                            "viewports": [tag],
                        }
                    elif tag not in failed_requests_map[key]["viewports"]:
                        failed_requests_map[key]["viewports"].append(tag)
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
            desktop_page.wait_for_timeout(500)
            load_time_ms = int((time.perf_counter() - t0) * 1000)

            if resp is not None:
                main_status = resp.status
            final_url = desktop_page.url or normalized_url

            _auto_scroll_and_wait_images(desktop_page)
            desktop_dom = desktop_page.evaluate(_DOM_INSPECT_JS)
            _capture_full_page(desktop_page, desktop_screenshot_path, width=1440, max_height=6000)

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

            # 2. Mobile audit (390x844) + full-page screenshot after auto-scroll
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
            mobile_page.wait_for_timeout(500)
            _auto_scroll_and_wait_images(mobile_page)
            mobile_dom = mobile_page.evaluate(_DOM_INSPECT_JS)
            _capture_full_page(mobile_page, screenshot_path, width=390, max_height=7000)
            mobile_ctx.close()
        finally:
            browser.close()

    failed_requests = list(failed_requests_map.values())
    failed_statuses = {r["status"] for r in failed_requests}
    failed_urls = {r["url"] for r in failed_requests}
    failed_image_urls = {r["url"] for r in failed_requests if r.get("type") == "image"}

    # Filter out generic console "Failed to load resource: ... status of 404/4xx/5xx" when already captured in failed_requests
    filtered_console_errors: list[str] = []
    for tag, raw_msg in console_errors:
        m = re.search(r"failed to load resource:.*?(?:status of\s+)?(\d{3})", raw_msg, flags=re.IGNORECASE)
        if m:
            logged_code = int(m.group(1))
            if logged_code in failed_statuses or (logged_code >= 400 and failed_requests):
                continue
        entry = f"[{tag}] {raw_msg}"
        if entry not in filtered_console_errors:
            filtered_console_errors.append(entry)

    # Merge broken images across viewports & exclude URLs already reported under HTTP >= 400
    all_dom_broken_images = list(
        dict.fromkeys(
            (desktop_dom.get("brokenImages") or []) + (mobile_dom.get("brokenImages") or [])
        )
    )
    remaining_broken_images = [src for src in all_dom_broken_images if src not in failed_urls]
    total_images = max(desktop_dom.get("totalImages", 0), mobile_dom.get("totalImages", 0))
    seo = desktop_dom.get("seo") or {}

    # Merge dead links across Desktop & Mobile (preserving order, deduplicated)
    dead_links_all = list(
        dict.fromkeys(
            (desktop_dom.get("deadLinksList") or []) + (mobile_dom.get("deadLinksList") or [])
        )
    )
    dead_links_count = len(dead_links_all)

    # Merge empty price elements across Desktop & Mobile
    empty_prices_all = list(
        dict.fromkeys(
            (desktop_dom.get("emptyPrices") or []) + (mobile_dom.get("emptyPrices") or [])
        )
    )

    mobile_sw = int(mobile_dom.get("scrollWidth") or 0)
    mobile_iw = int(mobile_dom.get("innerWidth") or 390)
    mobile_overflow_px = max(0, mobile_sw - mobile_iw)
    mobile_overflow = mobile_overflow_px > 1

    critical: list[dict[str, Any]] = []
    warning: list[dict[str, Any]] = []
    passed: list[dict[str, Any]] = []
    score = 100

    # --- HTTP Main Status ---
    if main_status >= 400:
        critical.append(
            _make_finding(
                title=f"Trang chính trả về lỗi HTTP {main_status}",
                impact="Người dùng không thể truy cập bình thường vào trang đích; hãy kiểm tra đường dẫn hoặc trạng thái máy chủ.",
                items=[final_url],
            )
        )
        score -= 35
    else:
        passed.append(
            _make_finding(
                title=f"Trang chính phản hồi tốt (HTTP {main_status or 200})",
                impact="Máy chủ trả về mã thành công và mở trang ổn định.",
                items=[final_url],
            )
        )

    # --- JS Errors (classified in plain Vietnamese) ---
    if page_errors:
        critical.extend(_classify_js_errors(page_errors, is_pageerror=True))
        score -= min(25, 12 * len(page_errors))
    if filtered_console_errors:
        critical.extend(_classify_js_errors(filtered_console_errors, is_pageerror=False))
        score -= min(20, 8 * len(filtered_console_errors))
    if not page_errors and not filtered_console_errors:
        passed.append(
            _make_finding(
                title="Không có lỗi JavaScript trong Console",
                impact="Trang chạy sạch lỗi script trên cả Desktop (1440x900) và Mobile (390x844).",
            )
        )

    # --- Network >= 400 (grouped cleanly, 404 deduplicated from console) ---
    failed_404 = [r for r in failed_requests if r["status"] == 404]
    failed_other = [r for r in failed_requests if r["status"] != 404]
    if failed_404:
        all_404_images = all(r.get("type") == "image" for r in failed_404)
        items_404 = [
            f"[{', '.join(r['viewports'])}] [{_RESOURCE_TYPE_VI.get(r['type'], 'Tài nguyên')}] {r['url']}"
            for r in failed_404
        ]
        if all_404_images:
            title_404 = (
                f"Ảnh bị mất trên máy chủ (Lỗi 404 - {len(failed_404)} ảnh)"
                if len(failed_404) > 1
                else "Ảnh bị mất trên máy chủ (Lỗi 404)"
            )
            impact_404 = "Ảnh không tồn tại trên máy chủ sẽ hiển thị khung trống hoặc lỗi ảnh; hãy tải lại file ảnh lên đúng đường dẫn hoặc cập nhật lại link ảnh."
        else:
            title_404 = f"Tài nguyên không tồn tại trên máy chủ (Lỗi 404 - {len(failed_404)} mục)"
            impact_404 = "Các file ảnh, Script hoặc CSS báo 404 có thể làm vỡ giao diện hoặc hỏng chức năng; hãy khôi phục file hoặc sửa lại đường dẫn."
        critical.append(
            _make_finding(
                title=title_404,
                impact=impact_404,
                items=_cap_items(items_404, limit=30, unit="tài nguyên"),
            )
        )
    if failed_other:
        items_other = [
            f"[{', '.join(r['viewports'])}] [HTTP {r['status']}] [{_RESOURCE_TYPE_VI.get(r['type'], 'Tài nguyên')}] {r['url']}"
            for r in failed_other
        ]
        critical.append(
            _make_finding(
                title=f"Tài nguyên mạng tải thất bại ({len(failed_other)} mục lỗi HTTP >= 400)",
                impact="Máy chủ từ chối hoặc gặp sự cố khi trả về tài nguyên khiến trang thiếu nội dung; hãy kiểm tra quyền truy cập và cấu hình máy chủ.",
                items=_cap_items(items_other, limit=30, unit="tài nguyên"),
            )
        )
    if failed_requests:
        score -= min(20, 6 * len(failed_requests))
    else:
        passed.append(
            _make_finding(
                title="Tài nguyên mạng tải ổn định",
                impact="Không phát hiện tệp ảnh, Script, CSS hoặc API bị lỗi HTTP >= 400.",
            )
        )

    # --- Broken Images (after full auto-scroll & deduplicated from HTTP 404) ---
    if remaining_broken_images:
        critical.append(
            _make_finding(
                title=f"Phát hiện {len(remaining_broken_images)} hình ảnh bị vỡ khi hiển thị",
                impact="Ảnh đã tải xong sau khi cuộn toàn trang nhưng không hiển thị được (naturalWidth = 0); hãy kiểm tra file ảnh bị hỏng hoặc sai định dạng.",
                items=_cap_items(remaining_broken_images, limit=30, unit="ảnh"),
            )
        )
        score -= min(20, 8 * len(remaining_broken_images))
    elif not failed_image_urls:
        passed.append(
            _make_finding(
                title="Tất cả hình ảnh hiển thị bình thường",
                impact=f"Đã cuộn toàn trang kích hoạt lazy-load và kiểm tra {total_images} thẻ <img>, không phát hiện ảnh vỡ.",
            )
        )

    # --- Mobile Horizontal Overflow ---
    if mobile_overflow:
        critical.append(
            _make_finding(
                title=f"Giao diện bị tràn ngang trên Mobile (+{mobile_overflow_px}px)",
                impact="Người dùng điện thoại phải kéo ngang màn hình gây khó chịu; hãy kiểm tra các khối rộng quá 100% hoặc ảnh/bảng chưa co giãn.",
                items=[f"Chiều rộng nội dung {mobile_sw}px vượt khung màn hình {mobile_iw}px (Mobile 390x844)."],
            )
        )
        score -= 15
    else:
        passed.append(
            _make_finding(
                title="Không bị tràn ngang trên Mobile (390x844)",
                impact=f"Chiều rộng nội dung {mobile_sw}px vừa khít khung màn hình {mobile_iw}px.",
            )
        )

    # --- Menu / Navigation Health ---
    if broken_nav_links:
        critical.append(
            _make_finding(
                title=f"Phát hiện {len(broken_nav_links)} mục Menu dẫn tới trang lỗi",
                impact="Khách bấm vào mục điều hướng chính sẽ gặp trang lỗi và rời đi; hãy cập nhật lại đường dẫn hợp lệ cho các mục sau.",
                items=[
                    f"[Header / Menu] {nav_err['label']} (HTTP {nav_err['status']}) - {nav_err['url']}"
                    for nav_err in broken_nav_links[:10]
                ],
            )
        )
        score -= min(20, 8 * len(broken_nav_links))
    elif nav_links_checked > 0:
        passed.append(
            _make_finding(
                title=f"Thanh Menu khỏe mạnh ({nav_links_checked} link nội bộ)",
                impact="Tất cả liên kết điều hướng chính đều phản hồi tốt (HTTP < 400).",
            )
        )

    # --- Dead Links & Empty Buttons (100% full scan, cap at 30) ---
    if dead_links_count > 0:
        warning.append(
            _make_finding(
                title=f"Phát hiện {dead_links_count} nút/link chết không bấm được",
                impact="Các nút này chưa gắn đích đến hợp lệ khiến khách bấm vào không phản hồi; hãy bổ sung URL thật hoặc ẩn nút nếu chưa sử dụng.",
                items=_cap_items(dead_links_all, limit=30, unit="nút"),
            )
        )
        score -= min(10, 2 * dead_links_count)
    else:
        passed.append(
            _make_finding(
                title="Không có nút/link chết trên trang",
                impact="Tất cả thẻ liên kết hiển thị đều có đường dẫn hoặc chức năng tương tác hợp lệ.",
            )
        )

    # --- Empty Price Tags (bare "đ" / "VNĐ" without number) ---
    if empty_prices_all:
        warning.append(
            _make_finding(
                title=f"Phát hiện {len(empty_prices_all)} mục bị trống giá tiền",
                impact='Thẻ chỉ hiển thị đơn vị tiền tệ ("đ" hoặc "VNĐ") mà thiếu con số phía trước khiến khách tưởng dữ liệu bị lỗi; hãy điền giá cụ thể hoặc đổi thành "Liên hệ".',
                items=_cap_items(empty_prices_all, limit=30, unit="mục"),
            )
        )
        score -= min(10, 3 * len(empty_prices_all))

    # --- Load Time ---
    if load_time_ms >= 5000:
        warning.append(
            _make_finding(
                title=f"Tốc độ tải trang chậm ({_fmt_ms(load_time_ms)} ms)",
                impact="Trang tải lâu hơn 5 giây dễ làm tăng tỷ lệ thoát; hãy nén ảnh sang WebP, bật cache và giảm bớt script nặng để xuống dưới 3.000 ms.",
            )
        )
        score -= 10
    elif load_time_ms >= 3000:
        warning.append(
            _make_finding(
                title=f"Tốc độ tải trang trung bình ({_fmt_ms(load_time_ms)} ms)",
                impact="Có thể tối ưu thêm kích thước ảnh và tài nguyên tải đầu trang để đạt mức nhanh dưới 3.000 ms.",
            )
        )
        score -= 5
    else:
        passed.append(
            _make_finding(
                title=f"Tốc độ tải trang tốt ({_fmt_ms(load_time_ms)} ms)",
                impact="Trang hoàn tất tải ban đầu nhanh hơn ngưỡng 3.000 ms.",
            )
        )

    # --- SEO & Social Tags ---
    title = seo.get("title", "")
    if not title:
        warning.append(
            _make_finding(
                title="Thiếu thẻ tiêu đề <title>",
                impact="Thiếu tiêu đề làm giảm mạnh khả năng hiển thị trên Google và tab trình duyệt; hãy bổ sung thẻ <title> dài 10-70 ký tự.",
            )
        )
        score -= 10
    elif len(title) < 10 or len(title) > 70:
        warning.append(
            _make_finding(
                title=f"Độ dài thẻ <title> chưa tối ưu ({len(title)} ký tự)",
                impact="Tiêu đề quá ngắn hoặc quá dài dễ bị Google cắt bớt; hãy điều chỉnh về khoảng 10-70 ký tự.",
                items=[f'Tiêu đề hiện tại: "{title}"'],
            )
        )
        score -= 3
    else:
        passed.append(
            _make_finding(
                title="Thẻ <title> chuẩn SEO",
                impact=f'Tiêu đề dài {len(title)} ký tự, nằm trong ngưỡng khuyến nghị 10-70 ký tự.',
                items=[f'"{title}"'],
            )
        )

    meta_desc = seo.get("meta_description", "")
    if not meta_desc:
        warning.append(
            _make_finding(
                title="Thiếu thẻ meta description",
                impact="Thiếu mô tả ngắn khiến Google tự cắt đoạn ngẫu nhiên trên kết quả tìm kiếm; hãy thêm thẻ meta description khoảng 120-160 ký tự.",
            )
        )
        score -= 6
    else:
        passed.append(
            _make_finding(
                title="Có thẻ meta description",
                impact="Trang đã khai báo mô tả tóm tắt phục vụ hiển thị tìm kiếm.",
                items=[f"{meta_desc[:120]}{'...' if len(meta_desc) > 120 else ''}"],
            )
        )

    h1_count = int(seo.get("h1_count") or 0)
    if h1_count == 0:
        warning.append(
            _make_finding(
                title="Thiếu thẻ tiêu đề chính <h1>",
                impact="Thiếu thẻ <h1> khiến công cụ tìm kiếm khó xác định chủ đề chính của trang; hãy đặt đúng 1 thẻ <h1> cho tiêu đề nổi bật nhất.",
            )
        )
        score -= 6
    elif h1_count > 1:
        warning.append(
            _make_finding(
                title=f"Có nhiều hơn 1 thẻ <h1> ({h1_count} thẻ)",
                impact="Dùng nhiều thẻ <h1> làm loãng cấu trúc nội dung SEO; hãy chỉ giữ lại 1 thẻ <h1> chính và chuyển các tiêu đề phụ sang <h2>.",
            )
        )
        score -= 3
    else:
        passed.append(
            _make_finding(
                title="Cấu trúc thẻ <h1> hợp lệ",
                impact="Trang có đúng 1 thẻ tiêu đề chính <h1> rõ ràng.",
                items=[seo.get("h1_text", "")[:100]] if seo.get("h1_text") else [],
            )
        )

    og_title = seo.get("og_title", "")
    og_image = seo.get("og_image", "")
    if not og_title:
        warning.append(
            _make_finding(
                title="Thiếu thẻ og:title (Open Graph)",
                impact="Khi chia sẻ link lên Facebook, Zalo hoặc Telegram có thể không hiện đúng tiêu đề; hãy thêm thẻ meta property=\"og:title\".",
            )
        )
        score -= 4
    if not og_image:
        warning.append(
            _make_finding(
                title="Thiếu thẻ og:image (Open Graph)",
                impact="Khi gửi link qua mạng xã hội hoặc tin nhắn sẽ không có ảnh xem trước thu hút; hãy bổ sung ảnh chuẩn cho meta property=\"og:image\".",
            )
        )
        score -= 4
    if og_title and og_image:
        passed.append(
            _make_finding(
                title="Đầy đủ thẻ chia sẻ Open Graph (og:title, og:image)",
                impact="Đường dẫn trang sẽ hiển thị đầy đủ tiêu đề và ảnh xem trước khi chia sẻ mạng xã hội.",
                items=[og_title[:100]],
            )
        )

    # --- HTTPS & Cross-domain Redirect ---
    orig_host = (urlparse(normalized_url).hostname or "").lower().removeprefix("www.")
    final_parsed = urlparse(final_url)
    final_host = (final_parsed.hostname or "").lower().removeprefix("www.")
    if final_parsed.scheme != "https":
        warning.append(
            _make_finding(
                title="Thiếu bảo mật HTTPS (đang chạy HTTP)",
                impact="Trình duyệt sẽ gắn nhãn \"Không bảo mật\" khiến khách ngại điền thông tin; hãy cài đặt chứng chỉ SSL và chuyển hướng sang HTTPS.",
                items=[f"URL hiện tại: {final_url}"],
            )
        )
        score -= 8
    else:
        passed.append(
            _make_finding(
                title="Kết nối an toàn HTTPS",
                impact="Trang sử dụng chứng chỉ bảo mật SSL/HTTPS hợp lệ.",
                items=[final_url],
            )
        )

    if orig_host and final_host and orig_host != final_host:
        warning.append(
            _make_finding(
                title=f"Chuyển hướng sang tên miền khác ({final_host})",
                impact="Trang tự động chuyển sang tên miền mới; hãy kiểm tra lại xem chuyển hướng này có đúng chủ đích hay không.",
                items=[f"Từ {orig_host} chuyển hướng sang {final_url}"],
            )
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


_VISUAL_REVIEW_PROMPT = """Bạn là chuyên gia QA & UI/UX Designer cao cấp. Hãy quan sát kỹ ảnh chụp màn hình giao diện web (Desktop 1440x900 và/hoặc Mobile 390x844) của trang: {url}

Hãy "nhìn bằng mắt thật" và soi kỹ cả lỗi thẩm mỹ lẫn các lỗi nội dung thực tế dễ lọt mắt trên Desktop và Mobile:
1. Bố cục, khoảng thở và che khuất: bố cục dính sát viền màn hình, thiếu padding/margin, chữ hoặc nút bị che khuất (ví dụ nút chat/nút nổi đè lên nội dung hoặc nút CTA), rớt chữ, cắt chữ bất thường, tràn khung, lệch căn lề giữa các thẻ (card).
2. Độ tương phản & font chữ tiếng Việt: màu chữ khó đọc trên nền ảnh/nền sáng/nền tối, vỡ dấu tiếng Việt, lỗi fallback font, hoặc khoảng trắng thừa bất thường.
3. Lỗi dữ liệu thực tế dễ lọt mắt:
   - Thẻ sản phẩm, phòng khách sạn hoặc dịch vụ bị trống giá (chỉ hiện chữ "đ" hoặc "VNĐ" mà không có con số, hoặc mất hẳn dòng giá).
   - Năm cũ lỗi thời xuất hiện trên tiêu đề, banner khuyến mãi hoặc chân trang (ví dụ ghi năm 2022, 2023, 2024 đã cũ).
   - Lỗi chính tả tiếng Việt rõ rệt hoặc định dạng tiền tệ không đồng nhất (chỗ dùng "đ", chỗ dùng "VNĐ", chỗ phân cách bằng dấu phẩy và chỗ dùng dấu chấm).

QUY TẮC VĂN PHONG BẮT BUỘC:
- Toàn bộ nội dung "summary", "title", "detail" BẮT BUỘC viết bằng tiếng Việt có dấu 100%, tuyệt đối không viết tiếng Anh.
- CHỈ dùng dấu trừ ngắn "-" khi ngắt ý hoặc liệt kê; TUYỆT ĐỐI KHÔNG dùng dấu gạch ngang dài hoặc dấu gạch nối trung bình.
- CHỈ dùng dấu ngoặc kép chuẩn "..." khi trích dẫn; KHÔNG dùng dấu nháy đơn đứng riêng trong câu tiếng Việt.

Trả về DUY NHẤT một JSON hợp lệ theo đúng cấu trúc sau (không thêm markdown hay giải thích ngoài JSON):
{{
  "ux_score": 85,
  "summary": "Nhận xét tổng quan ngắn gọn 1-2 câu về thẩm mỹ và trải nghiệm thị giác của giao diện.",
  "findings": [
    {{
      "severity": "Nghiêm trọng | Cảnh báo | Gợi ý",
      "device": "Desktop | Mobile | Cả hai",
      "title": "Tên vấn đề ngắn gọn",
      "detail": "Mô tả chi tiết vị trí trên ảnh và cách khắc phục cụ thể"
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


def _sanitize_ai_vi_text(text: str) -> str:
    cleaned = _sanitize_vi_punctuation(text)
    if not cleaned:
        return ""
    cleaned = cleaned.replace("\u2018", '"').replace("\u2019", '"')
    cleaned = re.sub(r"(?<!\w)'([^'\n]{1,60})'(?!\w)", r'"\1"', cleaned)
    return cleaned


def _normalize_visual_review(data: dict[str, Any], model_used: str) -> dict[str, Any]:
    try:
        ux_score = int(round(float(data.get("ux_score", 0))))
    except (TypeError, ValueError):
        ux_score = 0
    ux_score = max(0, min(100, ux_score))
    summary = _sanitize_ai_vi_text(str(data.get("summary") or "").strip()) or "Đã hoàn tất đánh giá giao diện bằng AI Vision."

    findings: list[dict[str, str]] = []
    for item in data.get("findings") or []:
        if not isinstance(item, dict):
            continue
        title = _sanitize_ai_vi_text(str(item.get("title") or "").strip())
        detail = _sanitize_ai_vi_text(str(item.get("detail") or "").strip())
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
